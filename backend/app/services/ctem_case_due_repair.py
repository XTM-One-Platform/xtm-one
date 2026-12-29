# SPDX-License-Identifier: Apache-2.0

"""#6869: once at upgrade, the due date of every case is its SLA again, unless a person or an agent chose it.

Before #6869 the SLA of a case moved alone: its due date stayed at the first SLA, and the mark of a breach
survived a later SLA. For each case (:func:`settle`):

- **who chose the date** is read from the history: a ``due`` event by a person or an agent whose date is the one
  the case holds now, on the case or, for a case a split created, on the cases it came from. An event for another
  date proves nothing: a merge brings in the events of the merged case;
- a date nobody chose becomes the SLA;
- a case a split created past its SLA was given a later date on purpose (#6024): its SLA moves to that date, so
  it does not turn overdue. An SLA a later merge gave is a real one and stays;
- a breach mark older than the SLA is cleared. When that SLA has passed too, the sweep raises its breach, at most
  ``case_sweep.SLA_BREACHES_PER_SWEEP`` a sweep; ``breaches_owed`` counts them.

An open case whose date changed gets one history line. ``updated_at`` stays, and no ticket is written. A second
pass changes nothing. :func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services import ctem_case_due as case_due
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6869"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:case-due-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-case-due-repair"
#: Cases locked and committed at once.
BATCH = 200
REPAIR_REASON = "deadline put back on the SLA (#6869)"


@dataclass
class History:
    """What the case history says of the dates, for every case."""

    #: ``{case id: [(event time, date, actor)]}`` of the dates a person or an agent set.
    chosen: dict[uuid.UUID, list[tuple[datetime, datetime, str]]] = field(default_factory=dict)
    #: ``{case id: {case it was split from: when}}``.
    origins: dict[uuid.UUID, dict[uuid.UUID, datetime]] = field(default_factory=dict)
    #: ``{case id: [(event time, note)]}`` of the notes saying which SLA a merge gave.
    merged: dict[uuid.UUID, list[tuple[datetime, str]]] = field(default_factory=dict)


def chosen_by(history: History, case_id: uuid.UUID, due: datetime | None) -> str | None:
    """Who chose *due* on *case_id* or on a case it was split from, the newest first; ``None`` when nobody did."""
    if due is None:
        return None
    seen: set[uuid.UUID] = set()
    waiting = [case_id]
    while waiting:
        current = waiting.pop(0)
        if current in seen:
            continue
        seen.add(current)
        found = [(at, actor) for at, date, actor in history.chosen.get(current, []) if date == due]
        if found:
            return max(found)[1]
        waiting.extend(history.origins.get(current, {}))
    return None


def _born_past(case: Any, history: History) -> bool:
    """Whether a split created *case* with an SLA that had already passed, still its own."""
    from app.services.ctem.cases.case_merge import MERGE_PRIORITY_REASON

    sla, created = clock.as_utc(case.sla_due_at), clock.as_utc(case.created_at)
    splits = list(history.origins.get(case.id, {}).values())
    if sla is None or created is None or not splits or sla >= created:
        return False
    split_at = max(splits)
    return not any(
        at > split_at and MERGE_PRIORITY_REASON in note and f"-> {sla.isoformat()}" in note
        for at, note in history.merged.get(case.id, [])
    )


def settle(case: Any, history: History) -> dict[str, Any]:
    """The columns of *case* that change, ``{}`` when none does; pure."""
    from app.services.ctem.cases.case_severity import DEFAULT_SLA_HOURS

    values: dict[str, Any] = {}
    sla, due = clock.as_utc(case.sla_due_at), clock.as_utc(case.due_at)
    open_case = case.state in OPEN_STATES
    chosen = case_due.is_chosen(case)
    if not chosen and (actor := chosen_by(history, case.id, due)):
        values["due_set_by"], chosen = actor, True
    if open_case and _born_past(case, history):
        created = clock.as_utc(case.created_at)
        hours = DEFAULT_SLA_HOURS.get(case.severity or "")
        if not chosen and due is not None and created is not None and due >= created:
            values["sla_due_at"] = sla = due
        elif chosen and created is not None and hours:
            values["sla_due_at"] = sla = created + timedelta(hours=hours)
    if not chosen and sla is not None and due != sla:
        values["due_at"] = sla
    breached_at = clock.as_utc(case.sla_breached_at)
    if open_case and not case.demo and breached_at is not None and sla is not None and breached_at < sla:
        values["sla_breached_at"] = None
    return values


async def read_history(db: AsyncSession) -> History:
    """The ``due``, ``split`` and merge priority events of every case."""
    from app.services.ctem.cases.case_merge import MERGE_PRIORITY_REASON

    history = History()
    columns = (
        CtemCaseEvent.case_id,
        CtemCaseEvent.at,
        CtemCaseEvent.actor,
        CtemCaseEvent.to_value,
        CtemCaseEvent.reason,
    )
    dues = select(*columns).where(CtemCaseEvent.kind == "due", CtemCaseEvent.actor != SYSTEM_ACTOR)
    for case_id, at, actor, to_value, _reason in (await db.execute(dues)).all():
        if (date := _date(to_value)) is not None:
            history.chosen.setdefault(case_id, []).append((_utc(at), date, actor))
    for case_id, at, _actor, to_value, _reason in (
        await db.execute(select(*columns).where(CtemCaseEvent.kind == "split"))
    ).all():
        try:
            created = uuid.UUID(str(to_value))
        except ValueError:
            continue
        history.origins.setdefault(created, {})[case_id] = _utc(at)
    notes = select(*columns).where(
        CtemCaseEvent.kind == "note",
        CtemCaseEvent.reason.startswith(f"Priority {MERGE_PRIORITY_REASON}", autoescape=True),
    )
    for case_id, at, _actor, _to, reason in (await db.execute(notes)).all():
        history.merged.setdefault(case_id, []).append((_utc(at), reason or ""))
    return history


def _utc(at: datetime) -> datetime:
    return clock.as_utc(at) or at


def _date(value: str | None) -> datetime | None:
    try:
        return clock.as_utc(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


def _line(case: Any, values: Mapping[str, Any], now: datetime) -> CtemCaseEvent | None:
    """The history line of an open case whose shown deadline changed."""
    if case.state not in OPEN_STATES:
        return None
    before = case.due_at if "due_at" in values else case.sla_due_at if "sla_due_at" in values else None
    after = values.get("due_at") or values.get("sla_due_at")
    if before is None or after is None:
        return None
    return CtemCaseEvent(
        case_id=case.id,
        actor=SYSTEM_ACTOR,
        kind=case_due.SLA_KIND,
        at=now,
        from_value=_utc(before).isoformat(),
        to_value=_utc(after).isoformat(),
        reason=REPAIR_REASON,
    )


async def _repair_batch(
    db: AsyncSession, ids: Iterable[uuid.UUID], history: History, now: datetime, totals: dict[str, int]
) -> set[str]:
    """Settle the cases *ids*; the verticals written. The caller commits."""
    verticals: set[str] = set()
    query = select(CtemCase).where(CtemCase.id.in_(list(ids))).order_by(CtemCase.id).with_for_update()
    for case in list(await db.scalars(query)):
        totals["cases"] += 1
        values = settle(case, history)
        if not values:
            continue
        totals["repaired"] += 1
        totals["chosen"] += int("due_set_by" in values)
        sla = clock.as_utc(values.get("sla_due_at", case.sla_due_at))
        if "sla_breached_at" in values and not case.sla_provisional and sla is not None and sla <= now:
            totals["breaches_owed"] += 1
        if (line := _line(case, values, now)) is not None:
            db.add(line)
        # ``updated_at`` is kept: the case did not change for its reader's "Last change".
        await db.execute(
            update(CtemCase)
            .where(CtemCase.id == case.id)
            .values(**values, updated_at=CtemCase.updated_at)
            .execution_options(synchronize_session=False)
        )
        verticals.add(case.vertical)
    return verticals


async def repair(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """Settle every case, :data:`BATCH` at a time, each batch committed.

    ``cases`` read, ``repaired``, ``chosen`` (a date someone chose, now recorded so), ``breaches_owed`` (a cleared
    mark whose current SLA has passed: the sweep raises it) and the ``verticals`` written.
    """
    now = now or datetime.now(UTC)
    totals = {"cases": 0, "repaired": 0, "chosen": 0, "breaches_owed": 0}
    verticals: set[str] = set()
    history = await read_history(db)
    ids = list(await db.scalars(select(CtemCase.id).order_by(CtemCase.id)))
    for start in range(0, len(ids), BATCH):
        verticals |= await _repair_batch(db, ids[start : start + BATCH], history, now, totals)
        await db.commit()
    return {**totals, "verticals": sorted(verticals)}


async def _upgrade_done() -> bool:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        # An unread marker only costs a pass that changes nothing it already settled.
        logger.warning("CTEM case due repair: marker not read (%s)", format_exception_message(exc))
        return False


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM case due repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, Any]:
    """:func:`repair`, once per repair version, one replica at a time; the cached views dropped after."""
    from app.core.database import async_session

    totals: dict[str, Any] = {"cases": 0, "repaired": 0, "chosen": 0, "breaches_owed": 0, "verticals": []}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    totals = await repair(db)
                if totals["repaired"]:
                    from app.services.ctem.cases.view_generation import forget_all_views

                    for vertical in totals["verticals"]:
                        await forget_all_views(vertical)
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.warning("CTEM #6869 case due repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM case due repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = ["UPGRADE_REPAIR_VERSION", "History", "chosen_by", "repair", "run_upgrade_repair", "settle"]
