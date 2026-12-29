# SPDX-License-Identifier: Apache-2.0

"""#5144: reopen, once at upgrade, the drift cases the declared-host sweep closed over an approved validation.

Before #5144 ``ctem_case_drift_declared.close_declared_drift_cases`` resolved a case in
``validating`` (a person had just answered the ``ctem.validation.non_readonly`` gate with an option
that starts the check) as ``host declared since`` and cancelled the answered decision: the approved
check never ran and nothing reopened the case (a passive drift records no exposure, so
``reopen_exposed_declared_cases`` never reads it).

This repair finds the resolved, non-demo cases whose last state event is the system's
``host declared since`` resolve and which were either ``validating`` at that close or carried an
approved validation not run by then (``ctem_case_asset_retire.validation_pending`` on the events
before the close), and reopens them to ``validating`` with the members that close closed. The sweep
now leaves a ``validating`` case alone, and the stall rule raises a ``validating`` case with no open
re-test item (#4802), so the owning loop runs the approved check. Idempotent: a reopened case is no
longer resolved. Bounded: at most :data:`REPAIR_LIMIT` cases per call; the candidates are read in
keyset batches of :data:`CANDIDATE_BATCH` until they run out, so quiet declared closes never crowd an
older close over an approved validation out of the pass.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a
time (an advisory lock), with a Redis marker (``ctem_upgrade_repairs``).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "5144"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:drift-validation-reopen:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-drift-validation-reopen"
#: Most cases one call reopens.
REPAIR_LIMIT = 500
#: Candidate cases read per keyset batch.
CANDIDATE_BATCH = 2000
#: Most calls one boot pass makes (each commits), a guard against a loop that never ends.
_MAX_ROUNDS = 200


async def reopen_validation_declared_closes(
    db: AsyncSession, *, events: Any = None, now: datetime | None = None
) -> int:
    """Reopen the cases a declared close resolved over an approved validation; how many. The caller commits."""
    from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
    from app.services.ctem.cases import case_asset_retire as retire
    from app.services.ctem.cases import case_drift_declared as drift
    from app.services.ctem.cases import case_topics
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events
    from app.services.ctem.scoping import case_history, pending_events
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    now = now or datetime.now(UTC)
    reopened = 0
    async for case_id in _candidates(db):
        if reopened >= REPAIR_LIMIT:
            break
        history = list(
            (
                await db.execute(
                    select(CtemCaseEvent).where(
                        CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind.in_(("state", "gate"))
                    )
                )
            )
            .scalars()
            .all()
        )
        states = [e for e in history if e.kind == "state"]
        if not states:
            continue
        last = max(states, key=lambda e: retire._aware_at(e.at) or now)
        if last.to_value != "resolved" or last.evidence != drift.DECLARED_SINCE or last.actor != SYSTEM_ACTOR:
            continue
        closed_at = retire._aware_at(last.at) or now
        case = await db.get(CtemCase, case_id, with_for_update=True, populate_existing=True)
        if case is None or case.state != "resolved":
            continue
        before = [e for e in history if e.kind == "gate" and (retire._aware_at(e.at) or now) <= closed_at]
        earlier = [
            v
            for v in (case.validations or [])
            if isinstance(v, dict) and (at := retire._aware_at(v.get("at"))) is not None and at <= closed_at
        ]
        if last.from_value != drift.VALIDATING and not retire.validation_pending(before, earlier):
            continue
        db.add(case_history.transition(case, drift.VALIDATING, now, reason=drift.VALIDATION_REOPEN_REASON))
        case.resolution_kind = None
        members = (
            (
                await db.execute(
                    select(CtemCaseIssue).where(
                        CtemCaseIssue.case_id == case_id,
                        CtemCaseIssue.source == SIGNAL_SOURCE,
                        CtemCaseIssue.open.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        closed = {
            issue
            for (issue,) in (
                await db.execute(
                    select(CtemCaseEvent.issue).where(
                        CtemCaseEvent.case_id == case_id,
                        CtemCaseEvent.kind == "issue_closed",
                        CtemCaseEvent.evidence == drift.DECLARED_SINCE,
                    )
                )
            ).all()
        }
        for member in members:
            issue = f"{SIGNAL_SOURCE}:{member.external_id}"
            if issue not in closed:
                continue
            member.open = True
            db.add(
                case_events.case_event(
                    case.id,
                    SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=issue,
                    reason=drift.VALIDATION_REOPEN_REASON[:300],
                )
            )
        reopened += 1
        logger.info("CTEM case %s reopened: %s", case.id, drift.VALIDATION_REOPEN_REASON)
        if events is not None:
            events.add(
                case_topics.CASE_REOPENED,
                pending_events.case_data(case),
                pending_events.event_id_of(case_topics.CASE_REOPENED, case, f"validation:{last.id}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if reopened:
        await db.flush()
    return reopened


async def _candidates(db: AsyncSession) -> AsyncIterator[Any]:
    """Every resolved, non-demo case with a system ``host declared since`` resolve, by id, in keyset batches."""
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.services.ctem.cases import case_drift_declared as drift
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    after: Any = None
    while True:
        query = (
            select(CtemCaseEvent.case_id)
            .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
            .where(
                CtemCaseEvent.kind == "state",
                CtemCaseEvent.to_value == "resolved",
                CtemCaseEvent.evidence == drift.DECLARED_SINCE,
                CtemCaseEvent.actor == SYSTEM_ACTOR,
                CtemCase.state == "resolved",
                CtemCase.demo.is_(False),
            )
        )
        if after is not None:
            query = query.where(CtemCaseEvent.case_id > after)
        batch = [
            row[0]
            for row in (await db.execute(query.distinct().order_by(CtemCaseEvent.case_id).limit(CANDIDATE_BATCH))).all()
        ]
        for case_id in batch:
            yield case_id
        if len(batch) < CANDIDATE_BATCH:
            return
        after = batch[-1]


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM drift validation reopen: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM drift validation reopen: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#5144: :func:`reopen_validation_declared_closes` once per repair version, one replica at a time. Never raises."""
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish
    from app.services.ctem.scoping import pending_events

    totals = {"cases_reopened": 0}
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
                for _ in range(_MAX_ROUNDS):
                    events = pending_events.PendingEvents()
                    async with async_session() as db:
                        count = await reopen_validation_declared_closes(db, events=events)
                        await db.commit()
                    await case_publish.publish_pending(events)
                    totals["cases_reopened"] += count
                    if count < REPAIR_LIMIT:
                        await _mark_upgrade_done()
                        break
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #5144 drift validation reopen at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM drift validation reopen at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "UPGRADE_REPAIR_VERSION",
    "reopen_validation_declared_closes",
    "run_upgrade_repair",
]
