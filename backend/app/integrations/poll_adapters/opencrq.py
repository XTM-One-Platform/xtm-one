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

"""The OpenCRQ job runs (``services/opencrq_job_events.py``): no outbound webhook to wait for."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from redis.asyncio import Redis

from app.integrations.poll_adapter import PollAdapter, PollRequest, compound_tool_credential
from app.models.assignment import Assignment
from app.services import opencrq_job_events
from app.services.event_poll_pages import (
    CURSOR_TTL_SECONDS,
    iso_instant,
    log_page_cut,
    note_backlog,
    oldest_page,
    seed_from_now,
)
from app.services.integration_event_filters import trigger_filter
from app.services.slack_events import seen_set_key as event_seen_set_key

logger = logging.getLogger(__name__)

_OPENCRQ_PAGE = 50


async def _poll_opencrq_job_runs(credential: str, event_type: str, wf: Assignment, redis: Redis) -> list[dict]:
    """Poll the OpenCRQ job runs that finished since the last check (``opencrq_job_events``).

    ``finishedFrom`` is inclusive: the run at the cursor comes back and the seen
    set skips it. The tenant is the trigger filter's ``tenant_id``, else the
    account's sole tenant. The first poll starts from now.

    The page is ONE event (``opencrq_job_events.coalesce_events``, #1417): a
    batch recompute starts one run, not one per job, and a run that processed
    nothing is no event. The runs a page covers that were already dispatched
    are left out, so a page fetched again starts nothing new.
    """
    cursor_key = f"event_cursor:{wf.id}"
    since = await redis.get(cursor_key)
    if not since:
        return await seed_from_now(redis, cursor_key)
    since = since.decode() if isinstance(since, bytes) else str(since)
    tenant_id = str(trigger_filter(getattr(wf, "trigger_config", None)).get("tenant_id") or "").strip()
    runs, base_url, tenant, err = await opencrq_job_events.list_finished_runs(
        credential, event_type, since, tenant_id=tenant_id, limit=_OPENCRQ_PAGE + 1
    )
    if err:
        logger.warning("OpenCRQ job-run poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
        return []

    def finished(run: dict) -> datetime:
        return iso_instant(run.get("finishedAt"))

    runs.sort(key=lambda r: (finished(r), str(r.get("id", ""))))
    page = oldest_page(runs, finished, _OPENCRQ_PAGE)
    log_page_cut(wf, "OpenCRQ", page)
    await note_backlog(redis, wf, "OpenCRQ", page.more)
    if page.cursor is not None and page.cursor.get("finishedAt"):
        await redis.set(cursor_key, str(page.cursor["finishedAt"]), ex=CURSOR_TTL_SECONDS)
    fresh = []
    for run in page.items:
        msg_id = opencrq_job_events.run_event(run, event_type, base_url=base_url, tenant_id=tenant)["message_id"]
        if msg_id and await redis.zscore(event_seen_set_key(wf.id), msg_id) is not None:
            continue
        fresh.append(run)
    return opencrq_job_events.coalesce_events(fresh, event_type, base_url=base_url, tenant_id=tenant)


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_opencrq_job_runs(request.credential, request.event, request.assignment, request.redis)


ADAPTER = PollAdapter(
    label="OpenCRQ",
    intervals=dict.fromkeys(opencrq_job_events.EVENTS, opencrq_job_events.POLL_INTERVAL_SECONDS),
    polls=dict.fromkeys(opencrq_job_events.EVENTS, _poll),
    # ``base_url||token``: an API key, or a token minted for the acting user on a platform-managed integration.
    credential=compound_tool_credential,
)
