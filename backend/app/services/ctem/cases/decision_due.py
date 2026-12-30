# SPDX-License-Identifier: Apache-2.0

"""The due date of a case's open decisions: the case deadline, until a person sets another one (#7328).

- :func:`at_create`: a decision filed with no date, or with one past the case deadline, takes that deadline;
- :func:`follow_case`: the case deadline moved, its open decisions move with it;
- :func:`follow_open`: the same for every open case, for the writers that move an SLA in bulk and the decisions filed
  before this rule.

An agent's earlier date (a margin before the deadline) is kept. A date a person wrote is never moved. No decision is
given a date already past: the deadline is then the hours of the case severity from now.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, String, and_, cast, func, or_, select

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import case_due, case_severity, decision_group_cards
from app.services.ctem.core import clock
from app.services.ctem.scoping import stale_decisions

logger = logging.getLogger(__name__)

#: The payload key of the case deadline the due date was taken from (ISO 8601): while both agree, it follows.
FROM_CASE_KEY = "due_from_case"
#: The payload key set when a person wrote the due date.
BY_PERSON_KEY = "due_set_by_person"
MOVED_NOTE = "Due date moved from {old} to {new}: it follows the deadline of the case."


def case_deadline(case: Any) -> datetime | None:
    """The deadline *case* shows: the earlier of its SLA, an indicative one included, and the date chosen (pure)."""
    return case_due.deadline_of(
        due=case_due.due_of(case),
        source=case_due.due_source_of(case),
        sla=clock.as_utc(case.sla_due_at),
        provisional=False,
    )


def _asked_by(ask: Any) -> datetime | None:
    raw = ask.get("deadline") if isinstance(ask, Mapping) else None
    try:
        return clock.as_utc(datetime.fromisoformat(str(raw).replace("Z", "+00:00"))) if raw else None
    except ValueError:
        return None


def due_for(case: Any, *, due_at: datetime | None, ask: Any, payload: Any, now: datetime) -> datetime | None:
    """The date a decision of *case* is due, given the ones it holds (pure)."""
    marks = payload if isinstance(payload, Mapping) else {}
    if marks.get(BY_PERSON_KEY):
        return clock.as_utc(due_at)
    current = min((d for d in (clock.as_utc(due_at), _asked_by(ask)) if d is not None), default=None)
    deadline = case_deadline(case)
    if deadline is None:
        return current
    if deadline <= now:
        hours = case_severity.DEFAULT_SLA_HOURS.get(str(case.severity or ""))
        return current or (now + timedelta(hours=hours) if hours else None)
    if current is None or current > deadline or marks.get(FROM_CASE_KEY) == current.isoformat():
        return deadline
    return current


def _dated(case: Any, due: datetime | None, ask: Any, payload: Any) -> tuple[Any, dict[str, Any]]:
    """The ask and payload of a decision of *case* due at *due* (pure)."""
    marks = {k: v for k, v in dict(payload or {}).items() if k != FROM_CASE_KEY}
    if due is not None and due == case_deadline(case) and not marks.get(BY_PERSON_KEY):
        marks[FROM_CASE_KEY] = due.isoformat()
    if due is not None and _asked_by(ask) is not None:
        ask = {**ask, "deadline": due.isoformat()}
    return ask, marks


async def at_create(
    db: Any, key: object, *, due_at: datetime | None, ask: Any, payload: Any, by_person: bool, now: datetime
) -> tuple[datetime | None, Any, Any]:
    """``(due_at, ask, payload)`` a decision keyed *key* is filed with; as given when it names no open case."""
    case_id = stale_decisions.case_id_of_key(key)
    if case_id is None:
        return due_at, ask, payload
    try:
        async with db.begin_nested():
            case = await db.get(CtemCase, case_id)
    except Exception:  # the decision is filed whatever the case read answers; the sweep dates it
        logger.warning("CTEM case %s unreadable; decision filed with its own due date", case_id, exc_info=True)
        return due_at, ask, payload
    if case is None or case.demo or case.state not in OPEN_STATES:
        return due_at, ask, payload
    given = dict(carry_marks(payload or {}, None))
    if by_person and due_at is not None:
        given[BY_PERSON_KEY] = True
    due = due_for(case, due_at=due_at, ask=ask, payload=given, now=now)
    return due, *_dated(case, due, ask, given)


def carry_marks(payload: Any, previous: Any) -> Any:
    """*payload*, rewritten by anyone, with the marks *previous* stored and no other: they are the platform's (pure)."""
    if not isinstance(payload, Mapping):
        return payload
    held = previous if isinstance(previous, Mapping) else {}
    keys = (FROM_CASE_KEY, BY_PERSON_KEY)
    return {**{k: v for k, v in payload.items() if k not in keys}, **{k: held[k] for k in keys if k in held}}


def mark_person(item: Any) -> None:
    """Record that a person wrote the due date of *item*, when it is a decision of a case."""
    if stale_decisions.case_id_of_key(item.correlation_key) is not None:
        item.payload = {**dict(item.payload or {}), BY_PERSON_KEY: True}


def _dating(item: Any, case: Any, now: datetime) -> tuple[datetime | None, Any, dict[str, Any]]:
    """The due date, ask and payload *item* takes from *case* (pure)."""
    due = due_for(case, due_at=item.due_at, ask=item.ask, payload=item.payload, now=now)
    return due, *_dated(case, due, item.ask, item.payload)


def _as_dated(item: Any, case: Any, now: datetime) -> bool:
    return _dating(item, case, now) == (clock.as_utc(item.due_at), item.ask, item.payload or {})


def _follow(item: Any, case: Any, now: datetime) -> bool:
    """Date *item* by *case*; whether its date changed."""
    from app.services.work_item import stamped_note
    from app.services.work_item_past_due import clear_past_due_mark

    before = clock.as_utc(item.due_at)
    due, item.ask, item.payload = _dating(item, case, now)
    if due == before:
        return False
    item.due_at = due
    clear_past_due_mark(item)
    if before is not None and due is not None:
        note = stamped_note(MOVED_NOTE.format(old=before.isoformat(), new=due.isoformat()), now)
        item.description = f"{note}\n\n{item.description}" if item.description else note
    return True


async def _follow_all(db: Any, pairs: list[tuple[Any, Any]], now: datetime) -> int:
    """Date each item of *pairs* by its case. A group is locked before its members, as its answer locks them."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES

    pairs = [(item, case) for item, case in pairs if not _as_dated(item, case, now)]
    if not pairs:
        return 0
    await db.flush()
    ids: set[uuid.UUID] = {g for item, _case in pairs if (g := decision_group_cards.group_id_of(item)) is not None}
    groups = {group_id: await decision_group_cards.locked_group(db, group_id) for group_id in sorted(ids, key=str)}
    dues: dict[uuid.UUID, dict[str, datetime | None]] = {}
    moved = 0
    for item, case in sorted(pairs, key=lambda pair: str(pair[0].id)):
        await db.refresh(item, with_for_update=True)
        if item.status in WORK_ITEM_TERMINAL_STATUSES or not _follow(item, case, now):
            continue
        moved += 1
        if (group_id := decision_group_cards.group_id_of(item)) is not None:
            dues.setdefault(group_id, {})[str(item.id)] = item.due_at
    for group_id, members in dues.items():
        if (group := groups.get(group_id)) is not None:
            decision_group_cards.redate_members(group, members, now)
    return moved


async def follow_case(db: Any, case: Any, *, now: datetime) -> int:
    """Date the open decisions of *case* by its deadline; how many moved. Never fails the write it rides on."""
    if getattr(case, "demo", False) or case.state not in OPEN_STATES:
        return 0
    try:
        async with db.begin_nested():
            items = await stale_decisions.open_decisions(db, str(case.id))
            return await _follow_all(db, [(item, case) for item in items], now)
    except Exception:
        logger.warning("CTEM case %s: its decisions did not take its deadline", case.id, exc_info=True)
        return 0


async def follow_open(db: Any, *, now: datetime | None = None) -> int:
    """Date every open decision of an open case by the case deadline; how many moved. The caller commits."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    decision = or_(
        WorkItem.needs_human.is_(True), WorkItem.blocked_reason.like(f"{stale_decisions.GROUPED_REASON_LEAD}%")
    )
    rows = await db.execute(
        select(WorkItem, CtemCase)
        .join(CtemCase, func.right(WorkItem.correlation_key, 36) == cast(CtemCase.id, String))
        .where(
            decision,
            WorkItem.correlation_key.like(f"{stale_decisions.DECISION_PREFIX}%"),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            CtemCase.state.in_(OPEN_STATES),
            CtemCase.demo.is_(False),
        )
    )
    return await _follow_all(db, [(item, case) for item, case in rows.all()], now or datetime.now(UTC))


def waits_on_case_or_person() -> ColumnElement[bool]:
    """SQL: a person is asked on the work item, or it is about an open case (its ``ctem:`` key or ``ctem_case_id``).

    Such an item is never cancelled for inactivity (``work_item.reap_work_items``).
    """
    from app.core.json_sql import when_json_parseable
    from app.models.work_item import WorkItem
    from app.services.work_item_ctem_case import CASE_LINK_FIELD

    case_id = cast(CtemCase.id, String)
    of_open_case = (
        select(CtemCase.id)
        .where(
            CtemCase.state.in_(OPEN_STATES),
            or_(
                and_(
                    WorkItem.correlation_key.like(f"{stale_decisions.DECISION_PREFIX}%"),
                    WorkItem.correlation_key.contains(case_id),
                ),
                when_json_parseable(WorkItem.payload, WorkItem.payload[CASE_LINK_FIELD].as_string() == case_id),
            ),
        )
        .correlate(WorkItem)
        .exists()
    )
    return or_(WorkItem.needs_human.is_(True), of_open_case)
