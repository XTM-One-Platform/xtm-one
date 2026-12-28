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

"""The Jira issue events: their poll (``services/jira_events.py``), their filter and their webhooks."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

from app.integrations.poll_adapter import PollAdapter, PollRequest, compound_tool_credential
from app.models.assignment import Assignment
from app.services import jira_events
from app.services.event_poll_pages import (
    CURSOR_TTL_SECONDS,
    iso_instant,
    log_page_cut,
    note_backlog,
    oldest_page,
    seed_from_now,
)
from app.services.integration_event_filters import FILTER_SIGNALS_KEY, trigger_filter

logger = logging.getLogger(__name__)

#: The connected Jira account per integration (``GET /myself``), read once a day.
_JIRA_SELF_TTL_SECONDS = 86400


async def _jira_self_account_id(redis: Redis, integration_id: str | None, base: str, headers: dict) -> str:
    key = f"jira_self_account:{integration_id}"
    cached = await redis.get(key) if integration_id else None
    if cached:
        return cached.decode() if isinstance(cached, bytes) else str(cached)
    account = await jira_events.self_account_id(base, headers)
    if account and integration_id:
        await redis.set(key, account, ex=_JIRA_SELF_TTL_SECONDS)
    return account


async def _poll_jira_issues(
    credential: str, event_type: str, wf: Assignment, redis: Redis, *, integration_id: str | None = None
) -> list[dict]:
    """Poll the Jira issues changed since the last check (``jira_events``).

    One ``/search/jql`` of the issues updated (created, for ``issue_created``)
    since the cursor, narrowed by the trigger filter in JQL, with their
    changelog and comments; each change after the cursor is one event, oldest
    first. The filter's ``self`` and ``ignore_self_triggered_events`` read the
    connected account (``GET /myself``, cached a day). The first poll starts
    from now.
    """
    from app.integrations.providers.jira._common import jira_headers, parse_jira_token

    cursor_key = f"event_cursor:{wf.id}"
    since_raw = await redis.get(cursor_key)
    if not since_raw:
        return await seed_from_now(redis, cursor_key)
    since_raw = since_raw.decode() if isinstance(since_raw, bytes) else str(since_raw)
    since = iso_instant(since_raw)
    base, token = parse_jira_token(credential)
    if not base or not token:
        logger.warning("Jira poll for assignment %s: the integration has no Jira site (cloud_id)", wf.id)
        return []
    headers = jira_headers(token)
    filter_config = trigger_filter(getattr(wf, "trigger_config", None))
    issues, more, err = await jira_events.search_issues(
        base, headers, jira_events.poll_jql(event_type, filter_config, since)
    )
    if err:
        logger.warning("Jira issue poll failed for assignment %s: %s", wf.id, str(err).splitlines()[0][:300])
        return []
    events: list[dict] = []
    # Read back a margin before the cursor: a change Jira indexed late is
    # still found, and the seen set skips what already ran.
    for issue in issues:
        events.extend(jira_events.issue_events(issue, event_type, since=since - jira_events.WINDOW_MARGIN))

    def occurred(event: dict) -> datetime:
        return jira_events.parse_instant(event.get("occurred_at"))

    events.sort(key=lambda e: (occurred(e), str(e.get("message_id", ""))))
    page = oldest_page(events, occurred, jira_events.SEARCH_PAGE)
    log_page_cut(wf, "Jira", page)
    await note_backlog(redis, wf, "Jira", page.more or more)
    if page.cursor is not None:
        await redis.set(
            cursor_key, occurred(page.cursor).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), ex=CURSOR_TTL_SECONDS
        )
    elif not more:
        # Nothing changed: the cursor moves to now, so the window stays small.
        await redis.set(cursor_key, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), ex=CURSOR_TTL_SECONDS)
    needs_self = getattr(wf, "ignore_self_triggered_events", False) or jira_events.names_self(filter_config)
    account = await _jira_self_account_id(redis, integration_id, base, headers) if needs_self and page.items else ""
    kept: list[dict] = []
    for event in page.items:
        if getattr(wf, "ignore_self_triggered_events", False) and jira_events.is_self_change(event, account):
            continue
        if account:
            event[FILTER_SIGNALS_KEY] = {"jira_self_account_id": account}
        kept.append(event)
    return kept


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_jira_issues(
        request.credential, request.event, request.assignment, request.redis, integration_id=request.integration_id
    )


async def _interval(redis: Redis, assignment_id: Any, seconds: int) -> int:
    """Its Jira webhook delivered within the day: the poll is a safety net."""
    from app.services import jira_webhooks

    delivered = bool(await redis.get(jira_webhooks.delivered_key(assignment_id)))
    return jira_webhooks.poll_interval(seconds, delivered)


def _filter_reason(_event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    signals = payload.get(FILTER_SIGNALS_KEY)
    signals = signals if isinstance(signals, Mapping) else {}
    account = str(signals.get("jira_self_account_id") or "")
    return jira_events.filter_reason(payload, filter_config, self_account_id=account)


ADAPTER = PollAdapter(
    # An assignment is acted on within the minute.
    intervals=dict.fromkeys(jira_events.EVENTS, jira_events.POLL_INTERVAL_SECONDS),
    interval=_interval,
    polls=dict.fromkeys(jira_events.EVENTS, _poll),
    # ``cloud_id||token``, refreshed when about to expire.
    credential=compound_tool_credential,
    event_filters=dict.fromkeys(jira_events.EVENTS, _filter_reason),
    # Jira dynamic webhooks (#11036): the poll stays the fallback.
    provisioner="app.services.jira_webhooks",
)
