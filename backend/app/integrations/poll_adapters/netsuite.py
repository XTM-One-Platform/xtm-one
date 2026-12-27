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

"""The NetSuite changes (``services/netsuite_events.py``): SuiteQL, within the account's concurrency limit."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from redis.asyncio import Redis

from app.integrations.poll_adapter import PollAdapter, PollRequest, compound_tool_credential
from app.models.assignment import Assignment
from app.services import netsuite_events
from app.services.event_poll_pages import CURSOR_TTL_SECONDS, log_page_cut, note_backlog, oldest_page
from app.services.integration_event_filters import trigger_filter
from app.services.slack_events import claim_seen

logger = logging.getLogger(__name__)


async def _poll_netsuite_changes(credential: str, event_type: str, wf: Assignment, redis: Redis) -> list[dict]:
    """Poll the NetSuite records changed since the last check (``netsuite_events``).

    Transactions: one SuiteQL read of the event's record types modified at or
    after the cursor (a NetSuite timestamp, never converted), oldest first; the
    record at the cursor comes back and the seen set skips it. Periods: the
    posting periods' flags diffed against the last snapshot. The first poll
    stores the cursor (the records at it marked seen) or the snapshot and runs
    nothing.
    """
    from app.integrations.providers.netsuite import parse_token, read_suiteql

    account_id = parse_token(credential).get("account_id") or ""
    cursor_key = f"event_cursor:{wf.id}"
    stored = await redis.get(cursor_key)
    if event_type == netsuite_events.ACCOUNTING_PERIOD_CHANGED:
        rows, _more, err = await read_suiteql(
            credential, netsuite_events.PERIODS_QUERY, 2000, "read accounting periods"
        )
        if err:
            logger.warning("NetSuite period poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
            return []
        previous = netsuite_events.load_snapshot(stored)
        snapshot = netsuite_events.period_snapshot(rows)
        if snapshot:
            await redis.set(cursor_key, netsuite_events.dump_snapshot(snapshot), ex=CURSOR_TTL_SECONDS)
        if previous is None:
            return []
        return netsuite_events.period_events(rows, previous, account_id=account_id)
    since = stored.decode() if isinstance(stored, bytes) else (str(stored) if stored else "")
    if not netsuite_events.is_timestamp(since):
        # First poll (or an unreadable cursor): start from the newest change, run nothing.
        rows, _more, err = await read_suiteql(
            credential, netsuite_events.seed_query(event_type), 1, "read the newest change"
        )
        if err:
            logger.warning("NetSuite change poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
            return []
        seed = str((rows[0] if rows else {}).get("cursor") or "")
        if not netsuite_events.is_timestamp(seed):
            await redis.set(cursor_key, netsuite_events.EPOCH, ex=CURSOR_TTL_SECONDS)
            return []
        # The next poll reads at or after the cursor, so the records modified at
        # the seed instant come back: they are marked seen now, never run.
        rows, _more, err = await read_suiteql(
            credential,
            netsuite_events.changes_query(event_type, None, seed),
            netsuite_events.PAGE + 1,
            "read the records at the newest change",
        )
        if err:
            logger.warning("NetSuite change poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
            return []
        for row in rows:
            if str(row.get("modified_at") or "") == seed:
                event = netsuite_events.transaction_event(row, event_type, account_id=account_id)
                if event["message_id"]:
                    await claim_seen(redis, wf.id, event["message_id"])
        await redis.set(cursor_key, seed, ex=CURSOR_TTL_SECONDS)
        return []
    filter_config = trigger_filter(getattr(wf, "trigger_config", None))
    rows, more, err = await read_suiteql(
        credential,
        netsuite_events.changes_query(event_type, filter_config, since),
        netsuite_events.PAGE + 1,
        "read changed records",
    )
    if err:
        logger.warning("NetSuite change poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
        return []

    def modified(row: dict) -> str:
        # Same fixed-width format throughout: the text orders as the time does.
        return str(row.get("modified_at") or "")

    rows.sort(key=lambda r: (modified(r), str(r.get("id", ""))))
    page = oldest_page(rows, modified, netsuite_events.PAGE)
    log_page_cut(wf, "NetSuite", page)
    await note_backlog(redis, wf, "NetSuite", page.more or more)
    if page.cursor is not None and netsuite_events.is_timestamp(modified(page.cursor)):
        await redis.set(cursor_key, modified(page.cursor), ex=CURSOR_TTL_SECONDS)
    return [netsuite_events.transaction_event(row, event_type, account_id=account_id) for row in page.items]


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_netsuite_changes(request.credential, request.event, request.assignment, request.redis)


def _filter_reason(_event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    return netsuite_events.filter_reason(payload, filter_config)


ADAPTER = PollAdapter(
    intervals=dict.fromkeys(netsuite_events.EVENTS, netsuite_events.POLL_INTERVAL_SECONDS),
    polls=dict.fromkeys(netsuite_events.EVENTS, _poll),
    # The account, the mode and the secret (``netsuite.compound_credential``).
    credential=compound_tool_credential,
    event_filters=dict.fromkeys(netsuite_events.EVENTS, _filter_reason),
)
