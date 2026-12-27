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

"""The Odoo records (``providers/odoo/events.py``): no webhook in the external API."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from redis.asyncio import Redis

from app.integrations.poll_adapter import PollAdapter, PollRequest, compound_tool_credential
from app.integrations.providers.odoo import events as odoo_events
from app.models.assignment import Assignment
from app.services.event_poll_pages import CURSOR_TTL_SECONDS, log_page_cut, note_backlog, oldest_page
from app.services.integration_event_filters import trigger_filter

logger = logging.getLogger(__name__)


async def _poll_odoo_records(credential: str, event_type: str, wf: Assignment, redis: Redis) -> list[dict[str, Any]]:
    """Poll the Odoo records of *event_type* stamped since the last check (``odoo.events``).

    The domain reads at or after the cursor (inclusive): the records at the
    cursor come back and the seen set skips them. The trigger filter narrows
    the search (company and journal ids, states). The first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    since = await redis.get(cursor_key)
    if not since:
        await redis.set(cursor_key, odoo_events.now_cursor(), ex=CURSOR_TTL_SECONDS)
        return []
    since = since.decode() if isinstance(since, bytes) else str(since)
    filter_config = trigger_filter(getattr(wf, "trigger_config", None))
    records, cred, err = await odoo_events.list_changed_records(
        credential, event_type, since, filter_config, limit=odoo_events.PAGE + 1
    )
    if err:
        logger.warning("Odoo poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
        return []

    def stamped(record: dict[str, Any]) -> str:
        return odoo_events.stamp_of(record, event_type)

    page = oldest_page(records, stamped, odoo_events.PAGE)
    log_page_cut(wf, "Odoo", page)
    await note_backlog(redis, wf, "Odoo", page.more)
    if page.cursor is not None:
        await redis.set(cursor_key, stamped(page.cursor), ex=CURSOR_TTL_SECONDS)
    return [odoo_events.record_event(record, event_type, credential=cred) for record in page.items]


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_odoo_records(request.credential, request.event, request.assignment, request.redis)


def _filter_reason(_event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    return odoo_events.filter_reason(payload, filter_config)


ADAPTER = PollAdapter(
    intervals=dict.fromkeys(odoo_events.EVENTS, odoo_events.POLL_INTERVAL_SECONDS),
    polls=dict.fromkeys(odoo_events.EVENTS, _poll),
    # ``base_url||database||login||api_key[||company_ids]``.
    credential=compound_tool_credential,
    event_filters=dict.fromkeys(odoo_events.EVENTS, _filter_reason),
)
