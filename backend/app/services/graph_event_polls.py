# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The Microsoft Graph events - mail, Teams, calendar, flags, To Do - as a trigger reads them.

The polls, the payload of each event (the same polled or notified by a Graph
subscription, ``services/graph_event_subscriptions.py``) and the filters on
their own keys. Reached through ``integrations/poll_adapters/microsoft.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
from redis.asyncio import Redis

from app.core.egress import egress_client
from app.integrations.providers.microsoft import GRAPH_API
from app.integrations.providers.microsoft._message_type import message_type
from app.models.assignment import Assignment
from app.services.assignment_dispatch import CONVERSATION_KEY_FIELD
from app.services.event_poll_pages import (
    CHANNEL_MESSAGE_PAGE,
    CURSOR_TTL_SECONDS,
    MAX_DISCOVERED_CHANNELS,
    iso_instant,
    log_page_cut,
    log_unfetched,
    note_backlog,
    oldest_page,
    seed_from_now,
)
from app.services.integration_event_filters import (
    FILTER_SIGNALS_KEY,
    needs_mail_headers,
    strings_of,
    trigger_filter,
)
from app.services.microsoft_posts import is_agent_mail
from app.services.teams_chat_posts import (
    chat_conversation_key,
    is_agent_teams_chat_post,
    is_agent_teams_post,
    thread_conversation_key,
)

logger = logging.getLogger(__name__)

# The latest threads of a channel a reply poll reads, with their replies.
_TEAMS_REPLY_THREADS = 50
# The chats a chat poll reads when the trigger names none.
_MAX_DISCOVERED_CHATS = 20
_CHAT_LIST_PAGE = 50
_CALENDAR_PAGE = 25
CALENDAR_SELECT = (
    "id,subject,start,end,location,organizer,isCancelled,createdDateTime,"
    "lastModifiedDateTime,seriesMasterId,webLink,iCalUId,attendees"
)
# An event first modified within this of its creation was created, not updated.
_CREATED_WITHIN = timedelta(seconds=60)
_FLAG_PAGE = 50
_TODO_PAGE = 50
_TODO_MAX_LISTS = 50
TODO_SELECT = "id,title,body,status,importance,dueDateTime,createdDateTime,lastModifiedDateTime,completedDateTime"
_FLAG_STATE_TTL_SECONDS = 86400 * 30
# What a deletion is told with, kept per event and per assignment: Graph sends
# only the id of a deleted event and answers "not found" when it is read back.
_CALENDAR_STATE_FIELDS = (
    "subject",
    "start",
    "end",
    "location",
    "organizer",
    "isCancelled",
    "seriesMasterId",
    "iCalUId",
)
_CALENDAR_STATE_TTL_SECONDS = 86400 * 30
# How long a deletion keeps its instant: past the hours Graph retries a
# notification for, so a redelivery carries the ``message_id`` of the first.
_CALENDAR_DELETION_TTL_SECONDS = 86400
# What one poll dispatches after the cursor: the oldest events, the rest left at
# the provider for the next poll. A first poll (no cursor) reads the
# latest page instead.
_MICROSOFT_MAIL_PAGE = 15
# Graph writes ``receivedDateTime`` to the second but filters on its sub-second
# value, so a second holding more mails than a page is read whole, at most this
# many mails, before the cursor moves past it.
_MICROSOFT_MAIL_SECOND_PAGE = 100
_MICROSOFT_MAIL_SECOND_MAX_PAGES = 10
_MICROSOFT_MAIL_SELECT = (
    "id,from,subject,bodyPreview,receivedDateTime,flag,conversationId,"
    "sentDateTime,toRecipients,ccRecipients,internetMessageId"
)
# Teams, Slack and Gmail cannot list the oldest first: a poll reads back to its
# cursor, at most this far, and dispatches the oldest of what it read. Past it,
# the oldest events are not fetched, which is logged.
_TEAMS_LIST_PAGE = 50  # Graph's maximum $top on channel messages
_TEAMS_MAX_LIST_PAGES = 5


def _mail_received_at(message: dict) -> datetime:
    return iso_instant(message.get("receivedDateTime"))


def _teams_created_at(message: dict) -> datetime:
    return iso_instant(message.get("createdDateTime"))


def _teams_touched_at(message: dict) -> datetime:
    """The last change to a channel message: never before it was created."""
    return max(_teams_created_at(message), iso_instant(message.get("lastModifiedDateTime")))


async def _graph_mail_page(client: httpx.AsyncClient, token: str, url: str, wf: Assignment) -> dict | None:
    """One Graph ``/me/messages`` listing; ``None`` (logged) when Graph refuses it."""
    resp = await client.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if resp.status_code != 200:
        logger.warning(
            "Microsoft Graph /messages returned %d for assignment %s – body: %s | request-id: %s",
            resp.status_code,
            wf.id,
            resp.text[:500] or "(empty)",
            resp.headers.get("request-id", "?"),
        )
        return None
    return resp.json()


def _past_second(instant: datetime) -> str:
    """A cursor ``gt`` reads strictly after the whole second *instant* falls in."""
    return instant.strftime("%Y-%m-%dT%H:%M:%S") + ".999Z"


def mail_listing(wf: Assignment) -> tuple[str, str]:
    """The Graph listing a mail trigger reads (its ``folder``, else every folder) and its ``$select``."""
    filter_config = trigger_filter(getattr(wf, "trigger_config", None))
    folder = filter_config.get("folder")
    base = (
        f"{GRAPH_API}/me/mailFolders/{quote(folder.strip(), safe='')}/messages"
        if isinstance(folder, str) and folder.strip()
        else f"{GRAPH_API}/me/messages"
    )
    select = _MICROSOFT_MAIL_SELECT
    if needs_mail_headers(filter_config):
        select += ",internetMessageHeaders"
    return base, select


def _graph_addresses(recipients: object) -> list[str]:
    return [
        address
        for recipient in (recipients if isinstance(recipients, list) else [])
        if isinstance(recipient, dict)
        and isinstance(address := (recipient.get("emailAddress") or {}).get("address"), str)
    ]


def microsoft_mail_payload(msg: dict, *, event: str = "new_email", signals: bool = False) -> dict:
    """The trigger payload of a Graph mail, polled or notified: one shape for both.

    With *signals* (the trigger has a filter), what only the filter reads - the
    recipients, the headers, the resource type - rides under
    ``FILTER_SIGNALS_KEY`` and is removed before the run is created.
    """
    sender = (msg.get("from") or {}).get("emailAddress") or {}
    payload = {
        "from": sender.get("address", ""),
        "from_name": sender.get("name", ""),
        # The visible recipients, addresses comma-joined (``{{trigger.to}}``):
        # empty on a Bcc-only send, which Graph lists under bccRecipients alone.
        "to": ", ".join(_graph_addresses(msg.get("toRecipients"))),
        "cc": ", ".join(_graph_addresses(msg.get("ccRecipients"))),
        "subject": msg.get("subject", ""),
        "body": msg.get("bodyPreview", ""),
        "received_at": msg.get("receivedDateTime", ""),
        "is_flagged": (msg.get("flag") or {}).get("flagStatus") == "flagged",
        "message_id": msg.get("id", ""),
        # The thread: the mail trigger's ordering key.
        "conversation_id": msg.get("conversationId", ""),
        # The RFC 5322 Message-ID, the same in every mailbox the mail reached:
        # the run's dedup key across assignments (``services/event_run_dedup.py``).
        "internet_message_id": msg.get("internetMessageId", "") or "",
        # ``message`` or a meeting kind (``meetingRequest``, ``meetingCancelled``,
        # ``meetingResponse``), read from the ``@odata.type`` the listing carries.
        "message_type": message_type(msg),
        "trigger_type": "integration_event",
        "event": event,
        "provider": "microsoft",
    }
    if signals:
        payload[FILTER_SIGNALS_KEY] = {
            "to": _graph_addresses(msg.get("toRecipients")),
            "cc": _graph_addresses(msg.get("ccRecipients")),
            "headers": msg.get("internetMessageHeaders"),
            "resource_type": msg.get("@odata.type"),
        }
    return payload


async def _read_mail_second(
    client: httpx.AsyncClient,
    token: str,
    instant: datetime,
    wf: Assignment,
    listing: tuple[str, str] | None = None,
) -> list[dict] | None:
    """Every mail Graph received within the second of *instant*.

    Bounded by ``_MICROSOFT_MAIL_SECOND_MAX_PAGES``: past it, the rest of that
    second is not fetched, which is logged. ``None`` when Graph refuses a page.
    """
    base, select = listing or (f"{GRAPH_API}/me/messages", _MICROSOFT_MAIL_SELECT)
    start = instant.replace(microsecond=0)
    url: str | None = (
        f"{base}"
        f"?$top={_MICROSOFT_MAIL_SECOND_PAGE}"
        "&$orderby=receivedDateTime asc"
        f"&$select={select}"
        f"&$filter=receivedDateTime ge {start.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        f" and receivedDateTime lt {(start + timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ')}"
    )
    mails: list[dict] = []
    for _ in range(_MICROSOFT_MAIL_SECOND_MAX_PAGES):
        data = await _graph_mail_page(client, token, url, wf)
        if data is None:
            return None
        mails.extend(data.get("value", []))
        url = data.get("@odata.nextLink")
        if not url:
            return mails
    log_unfetched(wf, "Microsoft mail", f"has more than {len(mails)} new events received within one second")
    return mails


async def poll_emails(
    token: str,
    wf: Assignment,
    redis: Redis,
    http: httpx.AsyncClient | None = None,
    *,
    integration_id: str | None = None,
) -> list[dict]:
    """Poll Microsoft Graph for new emails since last check.

    ``/me/messages`` spans every folder, so a mail the agent sent or drafted through
    this mailbox would read as new: it is skipped. The recipients and
    ``sentDateTime`` are read for that check only. ``conversation_id`` is the
    thread, the default ordering key of a mail trigger.
    """

    # The cursor is the receivedDateTime of the last email dispatched. After it,
    # the oldest first, one more than the page to see what follows it; a
    # first poll reads the latest page.
    cursor_key = f"event_cursor:{wf.id}"
    last_seen_dt = await redis.get(cursor_key)

    if last_seen_dt:
        order, top = "asc", _MICROSOFT_MAIL_PAGE + 1
    else:
        order, top = "desc", _MICROSOFT_MAIL_PAGE
    listing = mail_listing(wf)
    base, select = listing
    url = f"{base}?$top={top}&$orderby=receivedDateTime {order}&$select={select}"
    if last_seen_dt:
        url += f"&$filter=receivedDateTime gt {last_seen_dt}"

    client = http or egress_client()
    try:
        data = await _graph_mail_page(client, token, url, wf)
        if data is None:
            return []
        messages = data.get("value", [])
        if not messages:
            # No new messages — if first poll, set cursor to now
            if not last_seen_dt:
                await redis.set(
                    cursor_key,
                    datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    ex=CURSOR_TTL_SECONDS,
                )
            return []

        messages.sort(key=lambda msg: (_mail_received_at(msg), msg.get("id", "")))
        if last_seen_dt:
            page = oldest_page(messages, _mail_received_at, _MICROSOFT_MAIL_PAGE)
            messages = page.items
            cursor_dt = page.cursor.get("receivedDateTime", "")
            more = page.more
            stop = _mail_received_at(page.cursor)
            # The cursor would stay on the second it holds, or stop on a second
            # whose mails go past the page: ``gt`` that second returns its mails
            # again (Graph compares their sub-second value), so the poll would
            # read the same page forever. That second is read whole.
            if cursor_dt and (page.cut or stop == iso_instant(last_seen_dt).replace(microsecond=0)):
                second = await _read_mail_second(client, token, stop, wf, listing)
                if second is None:
                    log_page_cut(wf, "Microsoft mail", page)
                else:
                    earlier = [msg for msg in messages if _mail_received_at(msg) < stop]
                    at_stop = {msg.get("id", ""): msg for msg in messages if _mail_received_at(msg) == stop}
                    at_stop.update((msg.get("id", ""), msg) for msg in second)
                    messages = earlier + [at_stop[msg_id] for msg_id in sorted(at_stop)]
                    cursor_dt = _past_second(stop)
                    more = True
            await note_backlog(redis, wf, "Microsoft mail", more)
        else:
            cursor_dt = messages[-1].get("receivedDateTime", "")
    finally:
        if not http:
            await client.aclose()
    if cursor_dt:
        await redis.set(cursor_key, cursor_dt, ex=CURSOR_TTL_SECONDS)

    messages = [msg for msg in messages if not await is_agent_mail(redis, integration_id, msg, wf.id)]

    # Dispatched oldest first.
    signals = bool(trigger_filter(getattr(wf, "trigger_config", None)))
    return [microsoft_mail_payload(msg, signals=signals) for msg in messages]


async def _teams_channel_targets(
    client: httpx.AsyncClient, headers: dict, channels: list[str], wf: Assignment
) -> list[tuple[str, str, str]] | None:
    """``(team_id, channel_id, label)`` of the channels a Teams trigger reads.

    The configured ``team_id:channel_id`` entries, else the channels of the
    user's joined teams (capped at ``MAX_DISCOVERED_CHANNELS``). ``None`` when
    Graph refuses the discovery.
    """
    channel_targets: list[tuple[str, str, str]] = []
    if channels:
        for ch in channels:
            parts = ch.split(":", 1)
            if len(parts) == 2:
                channel_targets.append((parts[0], parts[1], ch))
        return channel_targets
    resp = await client.get(
        f"{GRAPH_API}/me/joinedTeams",
        headers=headers,
        params={"$select": "id,displayName"},
        timeout=20,
    )
    if resp.status_code != 200:
        logger.warning(
            "Graph /me/joinedTeams returned %d for assignment %s – %s",
            resp.status_code,
            wf.id,
            resp.text[:300],
        )
        return None
    for team in resp.json().get("value", []):
        team_id = team.get("id", "")
        team_name = team.get("displayName", "?")
        ch_resp = await client.get(
            f"{GRAPH_API}/teams/{team_id}/channels",
            headers=headers,
            params={"$select": "id,displayName"},
            timeout=20,
        )
        if ch_resp.status_code >= 400:
            continue
        for ch in ch_resp.json().get("value", []):
            ch_id = ch.get("id", "")
            label = f"{team_name}/{ch.get('displayName', '?')}"
            channel_targets.append((team_id, ch_id, label))
            if len(channel_targets) >= MAX_DISCOVERED_CHANNELS:
                break
        if len(channel_targets) >= MAX_DISCOVERED_CHANNELS:
            break
    return channel_targets


def graph_author(msg: dict) -> tuple[str, str]:
    """``(display name, user id)`` of a Teams message's author; empty for an app or system."""
    user = (msg.get("from") or {}).get("user") or {}
    return user.get("displayName", "") or "", user.get("id", "") or ""


async def poll_teams(
    token: str,
    channels: list[str],
    wf: Assignment,
    redis: Redis,
    http: httpx.AsyncClient | None = None,
) -> list[dict]:
    """Poll Microsoft Graph for new Teams channel messages.

    Uses per-channel endpoints (``/teams/{id}/channels/{id}/messages``)
    which work with delegated OAuth tokens.  The previous implementation
    used ``/me/chats/getAllMessages`` which requires application-only
    permissions and always returns 412 in delegated context.

    Channel format from the element picker: ``"team_id:channel_id"``.
    When no channels are configured, discovers all channels from the
    user's joined teams (capped at ``MAX_DISCOVERED_CHANNELS``).
    """

    cursor_key = f"event_cursor:{wf.id}"
    last_seen_dt = await redis.get(cursor_key)

    client = http or egress_client()
    headers = {"Authorization": f"Bearer {token}"}

    try:
        # -- resolve channel targets -----------------------------------------
        channel_targets = await _teams_channel_targets(client, headers, channels, wf)
        if channel_targets is None:
            return []

        if not channel_targets:
            if not last_seen_dt:
                await redis.set(
                    cursor_key,
                    datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    ex=CURSOR_TTL_SECONDS,
                )
            return []

        # -- poll messages per channel ----------------------------------------
        # Graph lists a channel's latest messages first and cannot sort them: after
        # the cursor, each channel is read back to it, and the oldest page across
        # the channels is dispatched. A first poll reads the latest page.
        since = iso_instant(last_seen_dt) if last_seen_dt else None
        fetched: list[tuple[str, str, str, dict]] = []
        for team_id, channel_id, label in channel_targets:
            url: str | None = f"{GRAPH_API}/teams/{team_id}/channels/{channel_id}/messages"
            params: dict | None = {"$top": str(_TEAMS_LIST_PAGE if since else CHANNEL_MESSAGE_PAGE)}
            pages = read = 0
            while url:
                resp = await client.get(url, headers=headers, params=params, timeout=30)
                if resp.status_code != 200:
                    logger.debug(
                        "Teams channel %s returned %d – skipping",
                        label,
                        resp.status_code,
                    )
                    if pages:
                        log_unfetched(wf, f"Teams channel {label}", "could not be read back to its cursor")
                    break
                data = resp.json()
                pages += 1
                listed = data.get("value", [])
                read += len(listed)
                reached = since is None
                for msg in listed:
                    # Whichever of the two dates the listing is sorted by, a message
                    # changed last before the cursor has nothing new after it.
                    if since is not None and _teams_touched_at(msg) <= since:
                        reached = True
                    if since is None or _teams_created_at(msg) > since:
                        fetched.append((team_id, channel_id, label, msg))
                url = data.get("@odata.nextLink")
                if reached or not url:
                    break
                if pages >= _TEAMS_MAX_LIST_PAGES:
                    log_unfetched(wf, f"Teams channel {label}", f"has more than the {read} messages a poll reads")
                    break
                params = None

        fetched.sort(key=lambda item: (_teams_created_at(item[3]), item[3].get("id", "")))
        cursor_dt = ""
        if since is not None:
            page = oldest_page(fetched, lambda item: _teams_created_at(item[3]), CHANNEL_MESSAGE_PAGE)
            fetched = page.items
            log_page_cut(wf, "Teams", page)
            await note_backlog(redis, wf, "Teams", page.more)
            if page.cursor is not None:
                cursor_dt = page.cursor[3].get("createdDateTime", "")
        elif fetched:
            cursor_dt = fetched[-1][3].get("createdDateTime", "")

        events: list[dict] = []
        signals = bool(trigger_filter(getattr(wf, "trigger_config", None)))
        for team_id, channel_id, label, msg in fetched:
            if msg.get("messageType", "") != "message":
                continue
            if await is_agent_teams_post(redis, team_id, channel_id, msg.get("id", ""), wf.id):
                continue
            event = {
                "text": (msg.get("body") or {}).get("content", ""),
                "from_name": graph_author(msg)[0],
                "channel_name": label,
                "team_id": team_id,
                "channel_id": channel_id,
                "created_at": msg.get("createdDateTime", ""),
                "message_id": msg.get("id", ""),
                "trigger_type": "integration_event",
                "event": "new_teams_message",
                "provider": "microsoft",
            }
            if signals:
                event[FILTER_SIGNALS_KEY] = {"from_id": graph_author(msg)[1]}
            events.append(event)

        # The cursor moves past every message read, a skipped one included.
        if cursor_dt:
            await redis.set(cursor_key, cursor_dt, ex=CURSOR_TTL_SECONDS)
        elif not last_seen_dt:
            await redis.set(
                cursor_key,
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                ex=CURSOR_TTL_SECONDS,
            )

        # Dispatched oldest first, across channels.
        return events
    finally:
        if not http:
            await client.aclose()


def _graph_filter_instant(instant: datetime) -> str:
    """A Graph ``$filter`` timestamp (milliseconds, UTC)."""
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def teams_reply_payload(
    reply: dict,
    *,
    team_id: str,
    channel_id: str,
    channel_name: str,
    parent_id: str,
    signals: bool = False,
) -> dict:
    """The trigger payload of a reply in a Teams channel thread, polled or notified."""
    name, user_id = graph_author(reply)
    payload = {
        "text": (reply.get("body") or {}).get("content", ""),
        "from_name": name,
        "channel_name": channel_name,
        "team_id": team_id,
        "channel_id": channel_id,
        "created_at": reply.get("createdDateTime", ""),
        "message_id": reply.get("id", ""),
        "parent_message_id": parent_id or reply.get("replyToId", "") or "",
        "trigger_type": "integration_event",
        "event": "new_teams_reply",
        "provider": "microsoft",
    }
    # One turn per thread: the replies of one thread run one at a time
    # and a sender's rapid replies coalesce (``services/chat_turn_coalescing.py``).
    thread = payload["parent_message_id"]
    if thread:
        payload[CONVERSATION_KEY_FIELD] = thread_conversation_key(team_id, channel_id, thread)
    if signals:
        payload[FILTER_SIGNALS_KEY] = {"from_id": user_id}
    return payload


async def poll_teams_replies(
    token: str,
    channels: list[str],
    wf: Assignment,
    redis: Redis,
    http: httpx.AsyncClient | None = None,
) -> list[dict]:
    """Poll the replies posted in Teams channel threads since the last check.

    Reads, per channel, its latest ``_TEAMS_REPLY_THREADS`` threads with their
    replies (``$expand=replies``) and dispatches the replies created after the
    cursor, oldest first. A reply to an older thread is past what a poll reads
    (a Graph subscription notifies every reply). The first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    last_seen_dt = await redis.get(cursor_key)
    if not last_seen_dt:
        return await seed_from_now(redis, cursor_key)
    since = iso_instant(last_seen_dt)
    client = http or egress_client()
    headers = {"Authorization": f"Bearer {token}"}
    fetched: list[tuple[str, str, str, str, dict]] = []
    try:
        targets = await _teams_channel_targets(client, headers, channels, wf)
        for team_id, channel_id, label in targets or []:
            resp = await client.get(
                f"{GRAPH_API}/teams/{team_id}/channels/{channel_id}/messages",
                headers=headers,
                params={"$top": str(_TEAMS_REPLY_THREADS), "$expand": "replies"},
                timeout=30,
            )
            if resp.status_code != 200:
                logger.debug("Teams channel %s returned %d for its replies – skipping", label, resp.status_code)
                continue
            for root in resp.json().get("value", []):
                for reply in root.get("replies") or []:
                    if isinstance(reply, dict) and _teams_created_at(reply) > since:
                        fetched.append((team_id, channel_id, label, root.get("id", ""), reply))
    finally:
        if not http:
            await client.aclose()

    fetched.sort(key=lambda item: (_teams_created_at(item[4]), item[4].get("id", "")))
    page = oldest_page(fetched, lambda item: _teams_created_at(item[4]), CHANNEL_MESSAGE_PAGE)
    log_page_cut(wf, "Teams replies", page)
    await note_backlog(redis, wf, "Teams replies", page.more)
    if page.cursor is not None:
        await redis.set(cursor_key, page.cursor[4].get("createdDateTime", ""), ex=CURSOR_TTL_SECONDS)

    signals = bool(trigger_filter(getattr(wf, "trigger_config", None)))
    events: list[dict] = []
    for team_id, channel_id, label, parent_id, reply in page.items:
        if reply.get("messageType", "") != "message":
            continue
        if await is_agent_teams_post(redis, team_id, channel_id, reply.get("id", ""), wf.id):
            continue
        events.append(
            teams_reply_payload(
                reply,
                team_id=team_id,
                channel_id=channel_id,
                channel_name=label,
                parent_id=parent_id,
                signals=signals,
            )
        )
    return events


def teams_chat_payload(
    msg: dict, *, chat_id: str, chat_topic: str = "", chat_type: str = "", signals: bool = False
) -> dict:
    """The trigger payload of a Teams chat message (1:1 or group), polled or notified."""
    name, user_id = graph_author(msg)
    payload = {
        "text": (msg.get("body") or {}).get("content", ""),
        "from_name": name,
        "chat_id": chat_id,
        "chat_topic": chat_topic or "",
        "chat_type": chat_type or msg.get("chatType", "") or "",
        "created_at": msg.get("createdDateTime", ""),
        "message_id": msg.get("id", ""),
        "trigger_type": "integration_event",
        "event": "new_teams_chat_message",
        "provider": "microsoft",
    }
    # One turn per chat: its messages run one at a time and a sender's
    # rapid messages coalesce (``services/chat_turn_coalescing.py``).
    if chat_id:
        payload[CONVERSATION_KEY_FIELD] = chat_conversation_key(chat_id)
    if signals:
        payload[FILTER_SIGNALS_KEY] = {"from_id": user_id}
    return payload


def _chat_segment(chat_id: str) -> str:
    return quote(chat_id, safe=":@.")


async def poll_chat_messages(
    token: str,
    chat_ids: list[str],
    wf: Assignment,
    redis: Redis,
    http: httpx.AsyncClient | None = None,
) -> list[dict]:
    """Poll new messages of the user's Teams chats (1:1 and group) since the last check.

    The chats of the trigger's ``chat_ids``, else those whose last message is
    newer than the cursor (``/me/chats``, at most ``_MAX_DISCOVERED_CHATS``).
    The first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    last_seen_dt = await redis.get(cursor_key)
    if not last_seen_dt:
        return await seed_from_now(redis, cursor_key)
    since = iso_instant(last_seen_dt)
    client = http or egress_client()
    headers = {"Authorization": f"Bearer {token}"}
    fetched: list[tuple[str, str, str, dict]] = []
    try:
        targets: list[tuple[str, str, str]] = [
            (chat_id, "", "") for chat_id in chat_ids if isinstance(chat_id, str) and chat_id.strip()
        ]
        if not targets:
            resp = await client.get(
                f"{GRAPH_API}/me/chats",
                headers=headers,
                params={"$top": str(_CHAT_LIST_PAGE), "$expand": "lastMessagePreview"},
                timeout=20,
            )
            if resp.status_code != 200:
                logger.warning(
                    "Graph /me/chats returned %d for assignment %s – %s", resp.status_code, wf.id, resp.text[:300]
                )
                return []
            for chat in resp.json().get("value", []):
                preview = chat.get("lastMessagePreview") or {}
                if iso_instant(preview.get("createdDateTime")) > since:
                    targets.append((chat.get("id", ""), chat.get("topic") or "", chat.get("chatType") or ""))
                if len(targets) >= _MAX_DISCOVERED_CHATS:
                    break
        for chat_id, topic, chat_type in targets:
            resp = await client.get(
                f"{GRAPH_API}/chats/{_chat_segment(chat_id)}/messages",
                headers=headers,
                params={
                    "$top": str(_CHAT_LIST_PAGE),
                    "$orderby": "lastModifiedDateTime desc",
                    "$filter": f"lastModifiedDateTime gt {_graph_filter_instant(since)}",
                },
                timeout=30,
            )
            if resp.status_code != 200:
                logger.debug("Teams chat %s returned %d – skipping", chat_id, resp.status_code)
                continue
            for msg in resp.json().get("value", []):
                if isinstance(msg, dict) and _teams_created_at(msg) > since:
                    fetched.append((chat_id, topic, chat_type, msg))
    finally:
        if not http:
            await client.aclose()

    fetched.sort(key=lambda item: (_teams_created_at(item[3]), item[3].get("id", "")))
    page = oldest_page(fetched, lambda item: _teams_created_at(item[3]), CHANNEL_MESSAGE_PAGE)
    log_page_cut(wf, "Teams chats", page)
    await note_backlog(redis, wf, "Teams chats", page.more)
    if page.cursor is not None:
        await redis.set(cursor_key, page.cursor[3].get("createdDateTime", ""), ex=CURSOR_TTL_SECONDS)

    signals = bool(trigger_filter(getattr(wf, "trigger_config", None)))
    events: list[dict] = []
    for chat_id, topic, chat_type, msg in page.items:
        if msg.get("messageType", "") != "message":
            continue
        if await is_agent_teams_chat_post(redis, chat_id, msg.get("id", ""), wf.id):
            continue
        events.append(teams_chat_payload(msg, chat_id=chat_id, chat_topic=topic, chat_type=chat_type, signals=signals))
    return events


def calendar_change_kind(event: dict, change_type: str = "") -> str:
    """``created``, ``updated`` or ``cancelled`` for a calendar event and its Graph change type.

    A deletion and a cancelled meeting are ``cancelled``; an event first modified
    within ``_CREATED_WITHIN`` of its creation is ``created``.
    """
    if change_type == "deleted" or event.get("isCancelled"):
        return "cancelled"
    if change_type == "created":
        return "created"
    created = iso_instant(event.get("createdDateTime"))
    modified = iso_instant(event.get("lastModifiedDateTime"))
    if change_type != "updated" and modified - created <= _CREATED_WITHIN:
        return "created"
    return "updated"


def _calendar_state_key(assignment_id: object, event_id: str) -> str:
    return f"event_calendar_state:{assignment_id}:{event_id}"


def _calendar_deletion_key(assignment_id: object, event_id: str) -> str:
    return f"event_calendar_deleted:{assignment_id}:{event_id}"


async def keep_calendar_events(redis: Redis, assignment_id: object, events: list[dict[str, Any]]) -> None:
    """Keep what this assignment last read of each event, for the deletion that
    may follow (``deleted_calendar_event``).

    One key per event, expiring on its own: a busy calendar never keeps an old
    event alive. Redis failing never stops the delivery.
    """
    try:
        for event in events:
            event_id = event.get("id", "")
            if not event_id:
                continue
            state = {field: event[field] for field in _CALENDAR_STATE_FIELDS if event.get(field)}
            # The addresses alone: what the content digest reads of an attendee.
            state["attendees"] = [
                {"emailAddress": {"address": ((a.get("emailAddress") or {}).get("address") or "")}}
                for a in (event.get("attendees") or [])
                if isinstance(a, dict)
            ]
            await redis.set(
                _calendar_state_key(assignment_id, event_id),
                json.dumps(state, separators=(",", ":")),
                ex=_CALENDAR_STATE_TTL_SECONDS,
            )
            # Read back, so it exists: a later deletion is a new one.
            await redis.delete(_calendar_deletion_key(assignment_id, event_id))
    except Exception as exc:
        logger.warning("Could not keep the calendar events of assignment %s: %r", assignment_id, exc)


async def deleted_calendar_event(redis: Redis, assignment_id: object, event_id: str) -> tuple[dict[str, Any], bool]:
    """A deleted event as this assignment last read it, and whether it had read it.

    ``lastModifiedDateTime`` is the instant the deletion was first notified,
    never the kept event's: the deletion is a change of its own, and Graph
    notifying it twice names the same one. The kept event is left to expire, so
    the second notification reads it too.
    """
    known: dict[str, Any] | None = None
    deleted_at = datetime.now(UTC).isoformat()
    try:
        raw = await redis.get(_calendar_state_key(assignment_id, event_id))
        if raw:
            known = json.loads(raw)
        key = _calendar_deletion_key(assignment_id, event_id)
        if not await redis.set(key, deleted_at, nx=True, ex=_CALENDAR_DELETION_TTL_SECONDS):
            first = await redis.get(key)
            deleted_at = (first.decode() if isinstance(first, bytes) else first) or deleted_at
    except Exception as exc:
        logger.warning("Could not read the calendar events of assignment %s: %r", assignment_id, exc)
    return {**(known or {}), "id": event_id, "lastModifiedDateTime": deleted_at}, known is not None


def calendar_event_payload(
    event: dict[str, Any], *, change_type: str = "", details_known: bool = True
) -> dict[str, Any]:
    """The trigger payload of a changed calendar event, polled or notified.

    ``message_id`` names this change (the event and when it changed), so each
    change of one event runs once; ``event_id`` names the event itself.
    ``is_deleted`` tells an event removed from the calendar from a meeting its
    organizer cancelled (both ``cancelled``); ``details_known`` is false for a
    deleted event the assignment had never read, its other fields empty.
    """
    start = event.get("start") or {}
    end = event.get("end") or {}
    organizer = (event.get("organizer") or {}).get("emailAddress") or {}
    event_id = event.get("id", "")
    modified = event.get("lastModifiedDateTime", "") or datetime.now(UTC).isoformat()
    kind = calendar_change_kind(event, change_type)
    deleted = change_type == "deleted"
    attendees = sorted(
        str(((a or {}).get("emailAddress") or {}).get("address") or "").lower()
        for a in (event.get("attendees") or [])
        if isinstance(a, dict)
    )
    # What an agent acts on, without the save instant: two saves that change
    # none of it share the digest, so the second is a duplicate run (#2216).
    content = json.dumps(
        [
            start.get("dateTime", ""),
            end.get("dateTime", ""),
            start.get("timeZone", ""),
            kind == "cancelled",
            # A cancelled meeting then removed from the calendar tells the agent
            # nothing new; a live one removed is not a cancellation (#6569).
            deleted and not event.get("isCancelled"),
            event.get("subject", ""),
            (event.get("location") or {}).get("displayName", ""),
            attendees,
        ],
        separators=(",", ":"),
    )
    return {
        "event_id": event_id,
        "change_kind": kind,
        "subject": event.get("subject", ""),
        "start": start.get("dateTime", ""),
        "end": end.get("dateTime", ""),
        "time_zone": start.get("timeZone", ""),
        "location": (event.get("location") or {}).get("displayName", ""),
        "organizer": organizer.get("address", ""),
        "organizer_name": organizer.get("name", ""),
        "is_cancelled": kind == "cancelled",
        "is_deleted": deleted,
        "details_known": details_known,
        "series_master_id": event.get("seriesMasterId", "") or "",
        # The event across calendars (an attendee's copy and the organizer's
        # share it): with ``last_modified_at``, the run's dedup key.
        "ical_uid": event.get("iCalUId", "") or "",
        "last_modified_at": event.get("lastModifiedDateTime", ""),
        # Digest of the time, cancellation, subject, location and attendees:
        # with ``ical_uid``, the run's dedup key.
        "content_digest": hashlib.sha256(content.encode()).hexdigest()[:16],
        "web_link": event.get("webLink", ""),
        "message_id": f"{event_id}@{modified}" if event_id else "",
        "trigger_type": "integration_event",
        "event": "calendar_event_changed",
        "provider": "microsoft",
    }


async def poll_calendar_changes(
    token: str, wf: Assignment, redis: Redis, http: httpx.AsyncClient | None = None
) -> list[dict]:
    """Poll the mailbox's calendar events created, updated or cancelled since the last check.

    Reads ``/me/events`` by ``lastModifiedDateTime``, oldest first. An event
    deleted outright leaves nothing to read back: only a Graph subscription
    notifies it. The first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    last_seen_dt = await redis.get(cursor_key)
    if not last_seen_dt:
        return await seed_from_now(redis, cursor_key)
    client = http or egress_client()
    try:
        resp = await client.get(
            f"{GRAPH_API}/me/events",
            headers={"Authorization": f"Bearer {token}"},
            params={
                "$top": str(_CALENDAR_PAGE + 1),
                "$orderby": "lastModifiedDateTime asc",
                "$filter": f"lastModifiedDateTime gt {last_seen_dt}",
                "$select": CALENDAR_SELECT,
            },
            timeout=30,
        )
    finally:
        if not http:
            await client.aclose()
    if resp.status_code != 200:
        logger.warning(
            "Microsoft Graph /me/events returned %d for assignment %s – %s", resp.status_code, wf.id, resp.text[:300]
        )
        return []
    changed = [e for e in resp.json().get("value", []) if isinstance(e, dict)]
    changed.sort(key=lambda e: (iso_instant(e.get("lastModifiedDateTime")), e.get("id", "")))
    page = oldest_page(changed, lambda e: iso_instant(e.get("lastModifiedDateTime")), _CALENDAR_PAGE)
    log_page_cut(wf, "Microsoft calendar", page)
    await note_backlog(redis, wf, "Microsoft calendar", page.more)
    if page.cursor is not None:
        await redis.set(cursor_key, page.cursor.get("lastModifiedDateTime", ""), ex=CURSOR_TTL_SECONDS)
    await keep_calendar_events(redis, wf.id, page.items)
    return [calendar_event_payload(event) for event in page.items]


def flag_change_payload(msg: dict, previous: str | None, *, signals: bool = False) -> dict:
    """The trigger payload of a mail whose follow-up flag changed, polled or notified.

    The mail's fields as ``new_email`` reads them, ``mail_id`` the mail itself
    and ``message_id`` this change (mail, new status, when).
    """
    status = (msg.get("flag") or {}).get("flagStatus") or "notFlagged"
    payload = microsoft_mail_payload(msg, event="email_flag_changed", signals=signals)
    payload.update(
        {
            "mail_id": msg.get("id", ""),
            "flag_status": status,
            "previous_flag_status": previous or "",
            "flag_due_at": ((msg.get("flag") or {}).get("dueDateTime") or {}).get("dateTime", ""),
            "message_id": f"{msg.get('id', '')}:{status}:{msg.get('lastModifiedDateTime', '')}"
            if msg.get("id")
            else "",
        }
    )
    return payload


async def flag_changes(redis: Redis, assignment_id: object, messages: list[dict]) -> list[tuple[dict, str | None]]:
    """The mails of *messages* whose flag status differs from the one this
    assignment last saw, with that previous status, and the new statuses kept.

    A mail never seen before counts as changed when it carries a flag (the
    default status is ``notFlagged``).
    """
    key = f"event_flag_state:{assignment_id}"
    ids = [m.get("id", "") for m in messages if m.get("id")]
    known: dict[str, str | None] = {}
    if ids:
        try:
            for msg_id, value in zip(ids, await redis.hmget(key, ids), strict=True):
                known[msg_id] = value.decode() if isinstance(value, bytes) else value
        except Exception as exc:
            logger.debug("Could not read the flag states of assignment %s: %r", assignment_id, exc)
    changes: list[tuple[dict, str | None]] = []
    seen: dict[str, str] = {}
    for msg in messages:
        msg_id = msg.get("id", "")
        if not msg_id:
            continue
        status = (msg.get("flag") or {}).get("flagStatus") or "notFlagged"
        previous = seen.get(msg_id, known.get(msg_id))
        if (previous is None and status != "notFlagged") or (previous is not None and previous != status):
            changes.append((msg, previous))
        seen[msg_id] = status
    if seen:
        try:
            await redis.hset(key, mapping=seen)
            await redis.expire(key, _FLAG_STATE_TTL_SECONDS)
        except Exception as exc:
            logger.debug("Could not keep the flag states of assignment %s: %r", assignment_id, exc)
    return changes


def todo_task_payload(task: dict, *, list_id: str, list_name: str, change_kind: str, signals: bool = False) -> dict:
    """The trigger payload of a changed To Do task, polled or notified.

    ``message_id`` names this change (the task and when it changed), so each
    change runs once; ``task_id`` and ``list_id`` name the task to act on.
    """
    task_id = str(task.get("id") or "")
    modified = str(task.get("lastModifiedDateTime") or "") or datetime.now(UTC).isoformat()
    payload = {
        "task_id": task_id,
        "list_id": list_id,
        "list_name": list_name,
        "change_kind": change_kind,
        "title": task.get("title", "") or "",
        "body": ((task.get("body") or {}).get("content") or "") if isinstance(task.get("body"), dict) else "",
        "status": task.get("status", "") or "",
        "importance": task.get("importance", "") or "",
        "due_date": ((task.get("dueDateTime") or {}).get("dateTime") or "")[:10],
        "created_at": task.get("createdDateTime", "") or "",
        "last_modified_at": task.get("lastModifiedDateTime", "") or "",
        "message_id": f"{task_id}@{modified}:{change_kind}" if task_id else "",
        "trigger_type": "integration_event",
        "event": "todo_task_changed",
        "provider": "microsoft",
    }
    if signals:
        payload[FILTER_SIGNALS_KEY] = {"list_wellknown": task.get("_list_wellknown", "")}
    return payload


async def todo_change_kind(redis: Redis, assignment_id: object, task: dict, *, deleted: bool = False) -> str:
    """``created`` / ``updated`` / ``completed`` / ``deleted`` for one task change, the
    status this assignment last saw kept (a task never seen counts as created)."""
    key = f"event_todo_state:{assignment_id}"
    task_id = str(task.get("id") or "")
    status = str(task.get("status") or "notStarted")
    previous: str | None = None
    try:
        raw = await redis.hget(key, task_id) if task_id else None
        previous = raw.decode() if isinstance(raw, bytes) else raw
        if task_id:
            if deleted:
                await redis.hdel(key, task_id)
            else:
                await redis.hset(key, task_id, status)
                await redis.expire(key, _FLAG_STATE_TTL_SECONDS)
    except Exception as exc:
        logger.debug("Could not keep the To Do task states of assignment %s: %r", assignment_id, exc)
    if deleted:
        return "deleted"
    if status == "completed" and previous != "completed":
        return "completed"
    if previous is None:
        created = iso_instant(task.get("createdDateTime"))
        modified = iso_instant(task.get("lastModifiedDateTime"))
        return "created" if modified - created <= _CREATED_WITHIN else "updated"
    return "updated"


def _list_names(value: Any) -> set[str]:
    return {s.casefold() for s in strings_of(value)}


def todo_list_matches(list_id: str, list_name: str, wellknown: str, filter_config: Mapping[str, Any]) -> bool:
    """Whether a To Do list passes ``lists`` / ``exclude_lists`` (ids or names; ``Tasks``
    also names the default list, ``wellknownListName`` ``defaultList``)."""
    names = {list_id.casefold(), list_name.casefold()} - {""}
    if wellknown == "defaultList":
        names.add("tasks")
    elif wellknown == "flaggedEmails":
        names.add("flagged emails")
    if names & _list_names(filter_config.get("exclude_lists")):
        return False
    wanted = _list_names(filter_config.get("lists"))
    return not wanted or bool(names & wanted)


def _todo_list_selected(todo_list: dict, filter_config: dict) -> bool:
    """Whether the trigger's ``lists`` / ``exclude_lists`` keep *todo_list* (by id or name)."""
    return todo_list_matches(
        str(todo_list.get("id") or ""),
        str(todo_list.get("displayName") or ""),
        str(todo_list.get("wellknownListName") or ""),
        filter_config,
    )


async def is_own_todo_change(redis: Redis, wf: Assignment, task: dict) -> bool:
    """A change the assignment's own run made, or (``exclude_self``) any platform write."""
    from app.services.microsoft_posts import is_own_todo_write

    exclude_self = bool(trigger_filter(getattr(wf, "trigger_config", None)).get("exclude_self"))
    return await is_own_todo_write(
        redis, task.get("id"), task.get("lastModifiedDateTime"), wf.id, exclude_self=exclude_self
    )


async def poll_todo_changes(
    token: str, wf: Assignment, redis: Redis, http: httpx.AsyncClient | None = None
) -> list[dict]:
    """Poll the To Do tasks created, updated or completed since the last check.

    Reads the task lists the filter keeps, then each list's tasks modified after
    the cursor; one cursor across the lists, oldest change first. A task
    deleted outright leaves nothing to read back: only a Graph subscription
    notifies it. The first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    last_seen = await redis.get(cursor_key)
    if not last_seen:
        return await seed_from_now(redis, cursor_key)
    if isinstance(last_seen, bytes):
        last_seen = last_seen.decode()
    since = iso_instant(last_seen)
    filter_config = trigger_filter(getattr(wf, "trigger_config", None))
    headers = {"Authorization": f"Bearer {token}"}
    client = http or egress_client()
    changed: list[dict] = []
    try:
        resp = await client.get(
            f"{GRAPH_API}/me/todo/lists", headers=headers, params={"$top": str(_TODO_MAX_LISTS)}, timeout=30
        )
        if resp.status_code != 200:
            logger.warning(
                "Microsoft Graph /me/todo/lists returned %d for assignment %s – %s",
                resp.status_code,
                wf.id,
                resp.text[:300],
            )
            return []
        lists = [tl for tl in resp.json().get("value", []) if isinstance(tl, dict) and tl.get("id")]
        for todo_list in lists:
            if not _todo_list_selected(todo_list, filter_config):
                continue
            list_id = str(todo_list["id"])
            tasks_resp = await client.get(
                f"{GRAPH_API}/me/todo/lists/{quote(list_id, safe='')}/tasks",
                headers=headers,
                params={
                    "$top": str(_TODO_PAGE + 1),
                    "$filter": f"lastModifiedDateTime gt {_graph_filter_instant(since)}",
                    "$select": TODO_SELECT,
                },
                timeout=30,
            )
            if tasks_resp.status_code != 200:
                logger.warning(
                    "Microsoft Graph To Do tasks of a list returned %d for assignment %s – %s",
                    tasks_resp.status_code,
                    wf.id,
                    tasks_resp.text[:300],
                )
                continue
            for task in tasks_resp.json().get("value", []):
                if isinstance(task, dict) and iso_instant(task.get("lastModifiedDateTime")) > since:
                    task["_list_id"] = list_id
                    task["_list_name"] = str(todo_list.get("displayName") or "")
                    task["_list_wellknown"] = str(todo_list.get("wellknownListName") or "")
                    changed.append(task)
    finally:
        if not http:
            await client.aclose()
    changed.sort(key=lambda t: (iso_instant(t.get("lastModifiedDateTime")), t.get("id", "")))
    page = oldest_page(changed, lambda t: iso_instant(t.get("lastModifiedDateTime")), _TODO_PAGE)
    log_page_cut(wf, "Microsoft To Do", page)
    await note_backlog(redis, wf, "Microsoft To Do", page.more)
    if page.cursor is not None:
        await redis.set(cursor_key, page.cursor.get("lastModifiedDateTime", ""), ex=CURSOR_TTL_SECONDS)
    signals = bool(filter_config)
    payloads: list[dict] = []
    for task in page.items:
        # The state is kept for every change, the agent's own included.
        kind = await todo_change_kind(redis, wf.id, task)
        if await is_own_todo_change(redis, wf, task):
            continue
        payloads.append(
            todo_task_payload(
                task, list_id=task["_list_id"], list_name=task["_list_name"], change_kind=kind, signals=signals
            )
        )
    return payloads


async def poll_flag_changes(
    token: str,
    wf: Assignment,
    redis: Redis,
    http: httpx.AsyncClient | None = None,
    *,
    integration_id: str | None = None,
) -> list[dict]:
    """Poll the mail whose follow-up flag changed since the last check.

    Reads the mail modified after the cursor (``lastModifiedDateTime``, oldest
    first, in the trigger's ``folder`` else every folder) and keeps those whose
    flag status changed (``flag_changes``). The first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    last_seen_dt = await redis.get(cursor_key)
    if not last_seen_dt:
        return await seed_from_now(redis, cursor_key)
    base, select = mail_listing(wf)
    client = http or egress_client()
    try:
        resp = await client.get(
            base,
            headers={"Authorization": f"Bearer {token}"},
            params={
                "$top": str(_FLAG_PAGE + 1),
                "$orderby": "lastModifiedDateTime asc",
                "$filter": f"lastModifiedDateTime gt {last_seen_dt}",
                "$select": select + ",lastModifiedDateTime",
            },
            timeout=30,
        )
    finally:
        if not http:
            await client.aclose()
    if resp.status_code != 200:
        logger.warning(
            "Microsoft Graph messages returned %d for the flags of assignment %s – %s",
            resp.status_code,
            wf.id,
            resp.text[:300],
        )
        return []
    modified = [m for m in resp.json().get("value", []) if isinstance(m, dict)]
    modified.sort(key=lambda m: (iso_instant(m.get("lastModifiedDateTime")), m.get("id", "")))
    page = oldest_page(modified, lambda m: iso_instant(m.get("lastModifiedDateTime")), _FLAG_PAGE)
    log_page_cut(wf, "Microsoft mail flags", page)
    await note_backlog(redis, wf, "Microsoft mail flags", page.more)
    if page.cursor is not None:
        await redis.set(cursor_key, page.cursor.get("lastModifiedDateTime", ""), ex=CURSOR_TTL_SECONDS)
    signals = bool(trigger_filter(getattr(wf, "trigger_config", None)))
    return [
        flag_change_payload(msg, previous, signals=signals)
        for msg, previous in await flag_changes(redis, wf.id, page.items)
        if not await is_agent_mail(redis, integration_id, msg, wf.id)
    ]


def teams_filter_reason(event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    if event == "new_teams_chat_message":
        chats = strings_of(filter_config.get("chat_ids"))
        if chats and str(payload.get("chat_id") or "") not in chats:
            return "chat is not in chat_ids"
    else:
        scope = filter_config.get("scope")
        channels = strings_of((scope or {}).get("teams_channel") if isinstance(scope, Mapping) else None) or strings_of(
            filter_config.get("channels")
        )
        here = f"{payload.get('team_id') or ''}:{payload.get('channel_id') or ''}"
        if channels and payload.get("channel_id") and here not in channels:
            return "channel is not in channels"
    authors = {entry.casefold() for entry in strings_of(filter_config.get("exclude_authors"))}
    if authors:
        signals = payload.get(FILTER_SIGNALS_KEY)
        signals = signals if isinstance(signals, Mapping) else {}
        author = {
            str(payload.get("from_name") or "").casefold(),
            str(payload.get("from_id") or signals.get("from_id") or "").casefold(),
        } - {""}
        if author & authors:
            return "author is excluded"
    return None


def calendar_filter_reason(_event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    kinds = {k.casefold() for k in strings_of(filter_config.get("change_kinds"))}
    if kinds and str(payload.get("change_kind") or "").casefold() not in kinds:
        return "change kind is not in change_kinds"
    return None


def todo_filter_reason(_event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    signals = payload.get(FILTER_SIGNALS_KEY) or {}
    wellknown = str(signals.get("list_wellknown") or "") if isinstance(signals, Mapping) else ""
    if not todo_list_matches(
        str(payload.get("list_id") or ""), str(payload.get("list_name") or ""), wellknown, filter_config
    ):
        return "task list is excluded or not in lists"
    kinds = {k.casefold() for k in strings_of(filter_config.get("change_kinds"))}
    if kinds and str(payload.get("change_kind") or "").casefold() not in kinds:
        return "change kind is not in change_kinds"
    return None


async def mailbox_addresses(client: httpx.AsyncClient, token: str) -> set[str]:
    """The addresses of the signed-in mailbox, its aliases included."""
    resp = await client.get(
        f"{GRAPH_API}/me",
        headers={"Authorization": f"Bearer {token}"},
        params={"$select": "mail,userPrincipalName,proxyAddresses"},
        timeout=20,
    )
    if resp.status_code != 200:
        return set()
    data = resp.json()
    addresses = {a for a in (data.get("mail"), data.get("userPrincipalName")) if isinstance(a, str)}
    return addresses | {
        proxy.split(":", 1)[1]
        for proxy in data.get("proxyAddresses") or []
        if isinstance(proxy, str) and proxy.lower().startswith("smtp:")
    }
