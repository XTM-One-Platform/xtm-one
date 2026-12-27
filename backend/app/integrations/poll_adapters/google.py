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

"""The Gmail messages: their poll, and the addresses of the mailbox."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from email.utils import getaddresses
from typing import Any

import httpx
from redis.asyncio import Redis

from app.core.egress import egress_client
from app.integrations.poll_adapter import PollAdapter, PollRequest
from app.integrations.providers.google import GMAIL_API
from app.models.assignment import Assignment
from app.services.event_poll_pages import CURSOR_TTL_SECONDS, log_page_cut, log_unfetched, note_backlog, oldest_page
from app.services.integration_event_filters import FILTER_SIGNALS_KEY, trigger_filter

logger = logging.getLogger(__name__)

_GMAIL_PAGE = 10
_GMAIL_LIST_MAX = 100
_GMAIL_DATE_CONCURRENCY = 5
# The headers a Gmail poll reads besides From / Subject / Date when the trigger
# has a filter (``integration_event_filters``).
_GMAIL_FILTER_HEADERS = [
    "To",
    "Cc",
    "Auto-Submitted",
    "Precedence",
    "List-Id",
    "List-Unsubscribe",
    "Content-Type",
    "Return-Path",
    "X-Auto-Response-Suppress",
]


def _gmail_internal_date(message: dict) -> int:
    """When Gmail received *message* (epoch ms); 0 when it does not say."""
    try:
        return int(message.get("internalDate") or 0)
    except (TypeError, ValueError):
        return 0


def _int_or_zero(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _header_addresses(value: str) -> str:
    """The addresses of an RFC 5322 address header (``To``, ``Cc``), comma-joined, names dropped."""
    return ", ".join(address for _name, address in getaddresses([value]) if address)


async def _gmail_received_dates(
    client: httpx.AsyncClient, token: str, wf: Assignment, redis: Redis, message_ids: list[str]
) -> dict[str, int]:
    """When Gmail received each of *message_ids* (epoch ms; 0 when it does not say).

    The listing does not say, and a backlog is listed again on every poll until it
    drains: each message is asked once, the answers kept per assignment.
    """
    key = f"event_gmail_dates:{wf.id}"
    dates: dict[str, int] = {}
    try:
        for msg_id, value in zip(message_ids, await redis.hmget(key, message_ids), strict=True):
            if value is not None:
                dates[msg_id] = int(value)
    except Exception as exc:
        logger.debug("Could not read the Gmail dates kept for assignment %s: %r", wf.id, exc)

    gate = asyncio.Semaphore(_GMAIL_DATE_CONCURRENCY)

    async def received(msg_id: str) -> tuple[str, int]:
        async with gate:
            resp = await client.get(
                f"{GMAIL_API}/users/me/messages/{msg_id}",
                headers={"Authorization": f"Bearer {token}"},
                params={"format": "minimal", "fields": "internalDate"},
                timeout=30,
            )
        return msg_id, _gmail_internal_date(resp.json()) if resp.status_code == 200 else 0

    missing = [msg_id for msg_id in message_ids if msg_id not in dates]
    dates.update(await asyncio.gather(*(received(msg_id) for msg_id in missing)))

    known = {msg_id: str(date) for msg_id, date in dates.items() if date}
    try:
        await redis.delete(key)
        if known:
            await redis.hset(key, mapping=known)
            await redis.expire(key, CURSOR_TTL_SECONDS)
    except Exception as exc:
        logger.debug("Could not keep the Gmail dates of assignment %s: %r", wf.id, exc)
    return dates


async def _poll_google_emails(
    token: str, wf: Assignment, redis: Redis, http: httpx.AsyncClient | None = None
) -> list[dict]:
    """Poll Gmail API for new emails."""

    cursor_key = f"event_cursor:{wf.id}"
    last_seen_ts = await redis.get(cursor_key)
    filter_config = trigger_filter(getattr(wf, "trigger_config", None))
    query = "is:unread"
    folder = filter_config.get("folder")
    if isinstance(folder, str) and folder.strip():
        query += f' label:"{folder.strip()}"'
    if last_seen_ts:
        query += f" after:{last_seen_ts}"
    metadata_headers = ["From", "To", "Cc", "Subject", "Date"]
    if filter_config:
        metadata_headers += [h for h in _GMAIL_FILTER_HEADERS if h not in metadata_headers]

    # Reuse the shared client when provided; otherwise create one for this call
    client = http or egress_client()
    # Set once the page is the oldest of a backlog: the cursor stops on it.
    backlog_cursor: int | None = None
    try:
        resp = await client.get(
            f"{GMAIL_API}/users/me/messages",
            headers={"Authorization": f"Bearer {token}"},
            params={"q": query, "maxResults": _GMAIL_LIST_MAX if last_seen_ts else _GMAIL_PAGE},
            timeout=30,
        )
        if resp.status_code != 200:
            logger.warning(
                "Gmail /messages returned %d for assignment %s – body: %s",
                resp.status_code,
                wf.id,
                resp.text[:500] or "(empty)",
            )
            return []
        data = resp.json()

        message_ids = [m["id"] for m in data.get("messages", [])]
        if not message_ids:
            if not last_seen_ts:
                await redis.set(cursor_key, str(int(datetime.now(UTC).timestamp())), ex=CURSOR_TTL_SECONDS)
            return []

        page_ids = message_ids[:_GMAIL_PAGE]
        if last_seen_ts:
            more = len(message_ids) > _GMAIL_PAGE or bool(data.get("nextPageToken"))
            await note_backlog(redis, wf, "Gmail", more)
            if more:
                # The listing has no specified order: the oldest page is picked by
                # when Gmail received each message, the cursor on the second the page
                # ends (``after:`` reads whole seconds).
                if data.get("nextPageToken"):
                    log_unfetched(wf, "Gmail", f"has more than {_GMAIL_LIST_MAX} unread messages after its cursor")
                received = await _gmail_received_dates(client, token, wf, redis, message_ids)
                ordered = sorted(message_ids, key=lambda msg_id: (received[msg_id], msg_id))
                page = oldest_page(ordered, lambda msg_id: received[msg_id] // 1000, _GMAIL_PAGE)
                log_page_cut(wf, "Gmail", page)
                page_ids = page.items
                # A cursor that did not move would list the same page again.
                backlog_cursor = max(received[page.cursor] // 1000, _int_or_zero(last_seen_ts) + 1)

        # The listing has no specified order: sorted by internalDate below.
        dated: list[tuple[int, str, dict]] = []
        for msg_id in page_ids:
            resp = await client.get(
                f"{GMAIL_API}/users/me/messages/{msg_id}",
                headers={"Authorization": f"Bearer {token}"},
                params={
                    "format": "metadata",
                    "metadataHeaders": metadata_headers,
                },
                timeout=30,
            )
            if resp.status_code != 200:
                logger.warning(
                    "Gmail /messages/%s returned %d for assignment %s",
                    msg_id,
                    resp.status_code,
                    wf.id,
                )
                continue
            msg = resp.json()
            headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
            event = {
                "from": headers.get("From", ""),
                "to": _header_addresses(headers.get("To", "")),
                "cc": _header_addresses(headers.get("Cc", "")),
                "subject": headers.get("Subject", ""),
                "body": msg.get("snippet", ""),
                "received_at": headers.get("Date", ""),
                "message_id": msg_id,
                # The thread: the mail trigger's ordering key.
                "thread_id": msg.get("threadId", ""),
                "trigger_type": "integration_event",
                "event": "new_email",
                "provider": "google",
            }
            if filter_config:
                event[FILTER_SIGNALS_KEY] = {
                    "to": headers.get("To", ""),
                    "cc": headers.get("Cc", ""),
                    "headers": headers,
                }
            dated.append((_gmail_internal_date(msg), msg_id, event))
        # Dispatched oldest first.
        dated.sort(key=lambda item: (item[0], item[1]))
        events = [event for _date, _id, event in dated]
    finally:
        if not http:
            await client.aclose()

    # Past a backlog's page, or now when everything listed was read.
    cursor = backlog_cursor if backlog_cursor is not None else int(datetime.now(UTC).timestamp())
    await redis.set(cursor_key, str(cursor), ex=CURSOR_TTL_SECONDS)

    return events


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_google_emails(request.credential, request.assignment, request.redis, request.http)


async def _mailbox_addresses(client: httpx.AsyncClient, token: str) -> set[str]:
    resp = await client.get(f"{GMAIL_API}/users/me/profile", headers={"Authorization": f"Bearer {token}"}, timeout=20)
    if resp.status_code == 200 and isinstance(resp.json().get("emailAddress"), str):
        return {resp.json()["emailAddress"]}
    return set()


ADAPTER = PollAdapter(intervals={"new_email": 300}, polls={"new_email": _poll}, mailbox_addresses=_mailbox_addresses)
