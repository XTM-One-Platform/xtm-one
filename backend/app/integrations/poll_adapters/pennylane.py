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

"""The Pennylane changelogs (``services/pennylane_events.py``): no webhook to a company token."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from redis.asyncio import Redis

from app.integrations.poll_adapter import PollAdapter, PollRequest, tool_credential
from app.models.assignment import Assignment
from app.services import pennylane_events
from app.services.event_poll_pages import (
    CURSOR_TTL_SECONDS,
    log_page_cut,
    note_backlog,
    oldest_page,
    seed_from_now,
)

logger = logging.getLogger(__name__)

# Changelog entries one Pennylane poll reads: each selected one costs a record read.
_PENNYLANE_PAGE = 50


async def _poll_pennylane_changes(
    credential: str, event_type: str, wf: Assignment, redis: Redis
) -> list[dict[str, Any]]:
    """Poll the Pennylane changelog entries processed since the last check (``pennylane_events``).

    ``start_date`` is inclusive: the entries at the cursor come back and the
    seen set skips them. The cursor moves past every entry of the page, the ones
    the event does not read included. The first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    since = await redis.get(cursor_key)
    if not since:
        return await seed_from_now(redis, cursor_key)
    since = since.decode() if isinstance(since, bytes) else str(since)
    entries, more, err = await pennylane_events.list_changes(credential, event_type, since, limit=_PENNYLANE_PAGE)
    if err:
        logger.warning("Pennylane changelog poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
        return []

    def processed(entry: dict[str, Any]) -> datetime:
        return pennylane_events.parse_instant(entry.get("processed_at"))

    entries.sort(key=lambda e: (processed(e), str(e.get("id", ""))))
    page = oldest_page(entries, processed, _PENNYLANE_PAGE)
    log_page_cut(wf, "Pennylane", page)
    await note_backlog(redis, wf, "Pennylane", page.more or more)
    if page.cursor is not None and page.cursor.get("processed_at"):
        await redis.set(cursor_key, str(page.cursor["processed_at"]), ex=CURSOR_TTL_SECONDS)
    return await pennylane_events.change_events(
        credential, event_type, pennylane_events.selected(page.items, event_type)
    )


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_pennylane_changes(request.credential, request.event, request.assignment, request.redis)


def _filter_reason(_event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    return pennylane_events.filter_reason(payload, filter_config)


ADAPTER = PollAdapter(
    intervals=dict.fromkeys(pennylane_events.EVENTS, pennylane_events.POLL_INTERVAL_SECONDS),
    polls=dict.fromkeys(pennylane_events.EVENTS, _poll),
    # The token, prefixed ``company_id||`` for a firm token.
    credential=tool_credential,
    event_filters=dict.fromkeys(pennylane_events.EVENTS, _filter_reason),
)
