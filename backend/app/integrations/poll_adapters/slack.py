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

"""The Slack channel messages: the poll, when the Slack events endpoint does not deliver them."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx
from redis.asyncio import Redis

from app.core.egress import egress_client
from app.integrations.poll_adapter import PollAdapter, PollRequest
from app.models.assignment import Assignment
from app.services.assignment_dispatch import CONVERSATION_KEY_FIELD
from app.services.event_poll_pages import (
    CHANNEL_MESSAGE_PAGE,
    CURSOR_TTL_SECONDS,
    MAX_DISCOVERED_CHANNELS,
    log_page_cut,
    log_unfetched,
    note_backlog,
    oldest_page,
)
from app.services.slack_conversations import conversation_key as slack_conversation_key
from app.services.slack_events import assignment_slack_channels, slack_message_key, slack_message_skipped
from app.services.slack_posts import is_agent_slack_post

logger = logging.getLogger(__name__)

_SLACK_LIST_PAGE = 200
_SLACK_MAX_LIST_PAGES = 5


def _slack_ts(ts: str) -> float:
    try:
        return float(ts)
    except (TypeError, ValueError):
        return 0.0


async def _poll_slack_messages(
    token: str,
    channels: list[str],
    wf: Assignment,
    redis: Redis,
    http: httpx.AsyncClient | None = None,
) -> list[dict]:
    """Poll Slack for new channel messages via ``conversations.history``.

    Channel IDs come from the element picker (Slack channel IDs like
    ``C01234567``).  When no channels are configured, discovers channels
    via ``conversations.list`` (capped at ``MAX_DISCOVERED_CHANNELS``).
    """

    cursor_key = f"event_cursor:{wf.id}"
    last_seen_ts = await redis.get(cursor_key)

    client = http or egress_client()
    headers = {"Authorization": f"Bearer {token}"}

    try:
        channel_targets: list[tuple[str, str]] = []  # (channel_id, label)

        if channels:
            for ch in channels:
                channel_targets.append((ch, ch))
        else:
            resp = await client.get(
                "https://slack.com/api/conversations.list",
                headers=headers,
                params={
                    "types": "public_channel,private_channel",
                    "exclude_archived": "true",
                    "limit": str(MAX_DISCOVERED_CHANNELS),
                },
                timeout=20,
            )
            if resp.status_code != 200:
                logger.warning(
                    "Slack conversations.list returned %d for assignment %s",
                    resp.status_code,
                    wf.id,
                )
                return []
            data = resp.json()
            if not data.get("ok"):
                logger.warning(
                    "Slack conversations.list error for assignment %s: %s",
                    wf.id,
                    data.get("error", "unknown"),
                )
                return []
            for ch in data.get("channels", []):
                channel_targets.append((ch["id"], ch.get("name", ch["id"])))

        if not channel_targets:
            if not last_seen_ts:
                await redis.set(
                    cursor_key,
                    str(datetime.now(UTC).timestamp()),
                    ex=CURSOR_TTL_SECONDS,
                )
            return []

        # Slack lists the latest first: after the cursor, each channel is read back
        # to it, and the oldest page across the channels is dispatched. A
        # first poll reads the latest page.
        fetched: list[tuple[str, str, dict]] = []
        for channel_id, label in channel_targets:
            params: dict[str, str] = {
                "channel": channel_id,
                "limit": str(_SLACK_LIST_PAGE if last_seen_ts else CHANNEL_MESSAGE_PAGE),
            }
            if last_seen_ts:
                params["oldest"] = last_seen_ts

            pages = read = 0
            while True:
                resp = await client.get(
                    "https://slack.com/api/conversations.history",
                    headers=headers,
                    params=params,
                    timeout=30,
                )
                data = resp.json() if resp.status_code == 200 else {}
                if not data.get("ok"):
                    logger.debug(
                        "Slack history for %s returned error: %s",
                        label,
                        data.get("error") or resp.status_code,
                    )
                    if pages:
                        log_unfetched(wf, f"Slack channel {label}", "could not be read back to its cursor")
                    break
                pages += 1
                messages = data.get("messages", [])
                fetched.extend((channel_id, label, msg) for msg in messages)
                read += len(messages)
                if not last_seen_ts or not data.get("has_more"):
                    break
                next_cursor = (data.get("response_metadata") or {}).get("next_cursor")
                if not next_cursor or pages >= _SLACK_MAX_LIST_PAGES:
                    log_unfetched(wf, f"Slack channel {label}", f"has more than the {read} new messages a poll reads")
                    break
                params = {**params, "cursor": next_cursor}

        fetched.sort(key=lambda item: (_slack_ts(item[2].get("ts", "")), item[0]))
        cursor_ts = ""
        if last_seen_ts:
            page = oldest_page(fetched, lambda item: _slack_ts(item[2].get("ts", "")), CHANNEL_MESSAGE_PAGE)
            fetched = page.items
            log_page_cut(wf, "Slack", page)
            await note_backlog(redis, wf, "Slack", page.more)
            if page.cursor is not None:
                cursor_ts = page.cursor[2].get("ts", "")
        elif fetched:
            cursor_ts = fetched[-1][2].get("ts", "")

        events: list[dict] = []
        for channel_id, label, msg in fetched:
            if slack_message_skipped(msg):
                continue
            if await is_agent_slack_post(redis, channel_id, msg.get("ts", ""), wf.id):
                continue
            events.append(
                {
                    "text": msg.get("text", ""),
                    "from_name": msg.get("user", ""),
                    "channel_name": label,
                    "channel_id": channel_id,
                    "created_at": msg.get("ts", ""),
                    "message_id": slack_message_key(channel_id, msg.get("ts", "")),
                    "trigger_type": "integration_event",
                    "event": "new_slack_message",
                    "provider": "slack",
                    # One turn per conversation, as the events endpoint stamps it.
                    CONVERSATION_KEY_FIELD: slack_conversation_key(channel_id, msg.get("ts", ""), msg.get("thread_ts")),
                }
            )

        # The cursor moves past every message read, a skipped one included.
        if cursor_ts:
            await redis.set(cursor_key, cursor_ts, ex=CURSOR_TTL_SECONDS)
        elif not last_seen_ts:
            await redis.set(
                cursor_key,
                str(datetime.now(UTC).timestamp()),
                ex=CURSOR_TTL_SECONDS,
            )

        # Dispatched oldest first, across channels.
        return events
    finally:
        if not http:
            await client.aclose()


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    channels = assignment_slack_channels(request.assignment.trigger_config)
    return await _poll_slack_messages(request.credential, channels, request.assignment, request.redis, request.http)


ADAPTER = PollAdapter(intervals={"new_slack_message": 300}, polls={"new_slack_message": _poll})
