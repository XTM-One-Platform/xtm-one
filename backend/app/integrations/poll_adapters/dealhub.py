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

"""The DealHub quote status changes (``services/dealhub_events.py``): the fallback of its webhooks."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from redis.asyncio import Redis

from app.integrations.poll_adapter import PollAdapter, PollRequest, tool_credential
from app.models.assignment import Assignment
from app.services import dealhub_events
from app.services.event_poll_pages import CURSOR_TTL_SECONDS

logger = logging.getLogger(__name__)


async def _poll_dealhub_quotes(credential: str, event_type: str, wf: Assignment, redis: Redis) -> list[dict[str, Any]]:
    """Poll the DealHub quotes whose status changed since the last check (``dealhub_events``).

    The cursor is the status map of the quotes read last time; the first poll
    records it and runs nothing. A read that fails leaves the cursor alone.
    """
    cursor_key = f"event_cursor:{wf.id}"
    known = dealhub_events.load_statuses(await redis.get(cursor_key))
    quotes, err = await dealhub_events.list_quotes(credential)
    if err:
        logger.warning("DealHub quote poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
        return []
    delivered = await dealhub_events.webhook_statuses(redis, wf.id)
    events, statuses = dealhub_events.poll_events(quotes, event_type, known, delivered=delivered)
    await redis.set(cursor_key, dealhub_events.dump_statuses(statuses), ex=CURSOR_TTL_SECONDS)
    return events


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_dealhub_quotes(request.credential, request.event, request.assignment, request.redis)


def _filter_reason(_event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    return dealhub_events.filter_reason(payload, filter_config)


ADAPTER = PollAdapter(
    intervals=dict.fromkeys(dealhub_events.EVENTS, dealhub_events.POLL_INTERVAL_SECONDS),
    # The events a poll can see: a status change.
    polls=dict.fromkeys(filter(dealhub_events.polled, dealhub_events.EVENTS), _poll),
    # ``host||token`` when the instance host is set, the bare token otherwise.
    credential=tool_credential,
    event_filters=dict.fromkeys(dealhub_events.EVENTS, _filter_reason),
)
