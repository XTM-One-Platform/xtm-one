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

"""The QuotaPath payouts (``providers/quotapath/events.py``): no webhook in its API."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

from app.integrations.poll_adapter import PollAdapter, PollRequest
from app.integrations.providers.quotapath import events as quotapath_events
from app.models.assignment import Assignment
from app.services.event_poll_pages import CURSOR_TTL_SECONDS
from app.services.slack_events import claim_seen

logger = logging.getLogger(__name__)


async def _poll_quotapath_payouts(api_key: str, event_type: str, wf: Assignment, redis: Redis) -> list[dict[str, Any]]:
    """Poll the QuotaPath payouts of *event_type* since the last check (``quotapath.events``).

    The cursor is a Unix time in seconds: the updated-since lists read from it
    (inclusive, the seen set skipping a payout already run); the unresolved
    list has no time filter and the seen set alone tells a new payout. The
    first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    since = await redis.get(cursor_key)
    now = int(datetime.now(UTC).timestamp())
    if not since:
        await redis.set(cursor_key, str(now), ex=CURSOR_TTL_SECONDS)
        if event_type == "payout_unresolved":
            # Mark what is owed today seen, so enabling the trigger replays nothing.
            rows, err = await quotapath_events.list_payouts(api_key, event_type, None)
            for row in rows if not err else []:
                msg_id = quotapath_events.payout_event(row, event_type)["message_id"]
                if msg_id:
                    await claim_seen(redis, wf.id, msg_id)
        return []
    try:
        since_ts = int(since.decode() if isinstance(since, bytes) else since)
    except ValueError:
        since_ts = now
    rows, err = await quotapath_events.list_payouts(api_key, event_type, since_ts)
    if err:
        logger.warning("QuotaPath payout poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
        return []
    await redis.set(cursor_key, str(now), ex=CURSOR_TTL_SECONDS)
    return [quotapath_events.payout_event(row, event_type) for row in rows]


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_quotapath_payouts(request.credential, request.event, request.assignment, request.redis)


ADAPTER = PollAdapter(
    intervals=dict.fromkeys(quotapath_events.EVENTS, quotapath_events.POLL_INTERVAL_SECONDS),
    polls=dict.fromkeys(quotapath_events.EVENTS, _poll),
)
