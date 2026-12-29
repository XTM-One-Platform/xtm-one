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

"""The work item the hourly sweep keeps on a fleet's orchestrator about its shared state (#7287).

``services/shared_state.py`` counts what each fleet has left (oversize and stale
entries, ``report_shared_state_hygiene``) and files the item. This module says
what the item holds, whether anybody would read it, and settles the ones
already open, found by their key prefix so that the item of an archived or
deleted fleet is reached too:

* **brought up to date** when the counts or the key names changed: title,
  payload and the platform's text of the description, nothing else. No note, no
  event, no move of ``last_activity_at``; what people and agents wrote around
  the text stays.
* **closed** with its reason when nothing is left (``done``), or when it has no
  reader any more (``cancelled``): the fleet is gone or has no enabled
  orchestrator, the orchestrator changed, or no inbox and no listener of its
  owner takes it.
* **left alone** when an agent holds it, a person is asked, or a person's
  answer is on it.

Whether an item is read is the answer of the ``not_picked_up`` fleet health
finding (``services/fleet_health_signals.py``), so the platform never files an
item it then reports as stranded.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message, safe_uuid
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services.shared_state import (
    HYGIENE_REPORT_END,
    HYGIENE_REPORT_START,
    SHARED_STATE_HYGIENE_KEY_PREFIX,
    SHARED_STATE_HYGIENE_REPORTED,
    hygiene_report_description,
)

logger = logging.getLogger(__name__)

#: The payload key of the counts, the key names and whom the item was filed for.
PAYLOAD_KEY = "shared_state_hygiene"


@dataclass(frozen=True)
class FleetHygiene:
    """What one fleet has left, and the item that says so."""

    fleet_id: uuid.UUID
    name: str
    owner: uuid.UUID | None
    workspace_id: uuid.UUID | None
    orchestrator: uuid.UUID
    counts: dict[str, int]
    keys: dict[str, list[str]]

    priority = "low"

    @property
    def left(self) -> bool:
        return any(self.counts.get(name, 0) for name in SHARED_STATE_HYGIENE_REPORTED)

    @property
    def title(self) -> str:
        return f"Shared-state hygiene: {self.counts['oversize']} oversize, {self.counts['stale']} stale"

    @property
    def description(self) -> str:
        return hygiene_report_description(self.name, self.counts, self.keys)

    @property
    def correlation_key(self) -> str:
        return f"{SHARED_STATE_HYGIENE_KEY_PREFIX}{self.fleet_id}"

    @property
    def payload(self) -> dict[str, Any]:
        filed_for = {"fleet_id": str(self.fleet_id), "orchestrator_agent_id": str(self.orchestrator)}
        return {PAYLOAD_KEY: {**filed_for, **self.counts, **self.keys}}


async def has_reader(report: FleetHygiene, *, now: datetime) -> bool:
    """Whether an inbox or a listener of the orchestrator would take the item of *report*."""
    from app.core.database import async_session
    from app.services.fleet_health_signals import new_item_not_picked_up

    item = WorkItem(
        id=uuid.uuid4(),
        user_id=report.owner,
        is_company_managed=report.owner is None,
        workspace_id=report.workspace_id,
        owner_agent_id=report.orchestrator,
        title=report.title,
        description=report.description,
        payload=report.payload,
        status="open",
        priority=report.priority,
        correlation_key=report.correlation_key,
    )
    async with async_session() as db:
        return not await new_item_not_picked_up(db, item, now)


async def settle_open_items(reports: Mapping[uuid.UUID, FleetHygiene], *, now: datetime) -> set[uuid.UUID]:
    """Bring every open hygiene item up to date or close it; the fleets whose item stays open.

    *reports* holds every live fleet with an enabled orchestrator, those with
    nothing left included. One item that cannot be settled is logged, counts
    as still open, and never stops the others.
    """
    from app.core.database import async_session
    from app.services.work_item import publish_transition

    async with async_session() as db:
        rows = (
            await db.execute(
                select(WorkItem.id, WorkItem.correlation_key)
                .where(
                    WorkItem.correlation_key.startswith(SHARED_STATE_HYGIENE_KEY_PREFIX, autoescape=True),
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    # The platform's own items: neither an agent's nor a person's with such a key.
                    WorkItem.created_by_agent_id.is_(None),
                    WorkItem.source != "manual",
                    WorkItem.action_mode.is_(None),
                )
                .order_by(WorkItem.created_at.asc())
            )
        ).all()
    kept: set[uuid.UUID] = set()
    for item_id, key in rows:
        fleet_id = safe_uuid((key or "").removeprefix(SHARED_STATE_HYGIENE_KEY_PREFIX))
        if fleet_id is None:
            continue
        try:
            closed_from = await _settle(item_id, reports.get(fleet_id), now=now)
        except Exception as exc:
            logger.warning("Shared-state hygiene item %s not settled: %s", item_id, format_exception_message(exc))
            closed_from = None
        if closed_from is None:
            kept.add(fleet_id)
        else:
            await publish_transition(item_id, previous_status=closed_from)
    return kept


async def _settle(item_id: uuid.UUID, report: FleetHygiene | None, *, now: datetime) -> str | None:
    """Settle one item under its row lock; the status it was closed from, ``None`` when it stays open."""
    from app.core.database import async_session

    async with async_session() as db:
        item = (
            await db.execute(select(WorkItem).where(WorkItem.id == item_id).with_for_update(skip_locked=True))
        ).scalar_one_or_none()
        if item is None or _in_hand(item):
            return None
        ending = await _ending(db, item, report, now)
        if ending is None:
            if report is not None and _said(item.payload) != _said(report.payload):
                item.title = report.title
                item.description = with_report(item.description, report.description)
                item.payload = {**(item.payload or {}), **report.payload, PAYLOAD_KEY: _refreshed(item, report)}
                await db.commit()
            return None
        previous = item.status
        item.status, item.result = ending
        item.last_activity_at = now
        await db.commit()
        return previous


def _in_hand(item: WorkItem) -> bool:
    """Whether an agent holds *item*, a person is asked, or a person's answer is on it.

    A claim whose run ended is released by the platform within a minute: the
    next pass settles the item.
    """
    from app.services.fleet_health_cards import card_in_hand

    return item.status not in ("open", "blocked") or bool(item.needs_human) or card_in_hand(item)


async def _ending(
    db: AsyncSession, item: WorkItem, report: FleetHygiene | None, now: datetime
) -> tuple[str, str] | None:
    """The final status and result of *item*, ``None`` while it has something to say and a reader."""
    from app.services.fleet_health_signals import _not_picked_up

    if report is None:
        return "cancelled", "Closed by the hourly sweep: the fleet is archived, deleted or has no enabled orchestrator."
    if not report.left:
        return "done", "Closed by the hourly sweep: the fleet has no oversize and no stale shared-state entry left."
    filed_for = _hygiene(item.payload).get("orchestrator_agent_id")
    # An item somebody handed to another agent stays there; one that followed a former orchestrator does not.
    handed_over = filed_for is not None and str(item.owner_agent_id) != filed_for
    if item.owner_agent_id != report.orchestrator and not handed_over:
        return "cancelled", "Closed by the hourly sweep: the fleet has another orchestrator."
    if await _not_picked_up(db, WorkItem.id == item.id, now):
        return "cancelled", (
            "Closed by the hourly sweep: no inbox and no listener of its owner takes this item. The entries are "
            "in the fleet's health (oversize_state, stale_state)."
        )
    return None


def _hygiene(payload: Any) -> dict[str, Any]:
    found = payload.get(PAYLOAD_KEY) if isinstance(payload, dict) else None
    return found if isinstance(found, dict) else {}


def _said(payload: Any) -> tuple[Any, ...]:
    """What an item tells its reader: the reported counts and the key names, in any order."""
    found = _hygiene(payload)
    return tuple(
        (found.get(name, 0), sorted(str(key) for key in found.get(f"{name}_keys") or []))
        for name in SHARED_STATE_HYGIENE_REPORTED
    )


def _refreshed(item: WorkItem, report: FleetHygiene) -> dict[str, Any]:
    """The payload entry of *report*, still naming the orchestrator *item* was filed for."""
    entry = dict(report.payload[PAYLOAD_KEY])
    filed_for = _hygiene(item.payload).get("orchestrator_agent_id")
    return {**entry, "orchestrator_agent_id": filed_for} if filed_for else entry


def with_report(description: str | None, report: str) -> str:
    """*description* with the platform's text replaced by *report*, what surrounds it kept.

    A description somebody rewrote without that text gets *report* below it.
    """
    text = description or ""
    # Notes go on top of the text: the last start is the platform's own.
    start = text.rfind(HYGIENE_REPORT_START)
    end = text.find(HYGIENE_REPORT_END, start) if start >= 0 else -1
    if end < 0:
        return f"{text.rstrip()}\n\n{report}" if text.strip() else report
    return text[:start] + report + text[end + len(HYGIENE_REPORT_END) :]
