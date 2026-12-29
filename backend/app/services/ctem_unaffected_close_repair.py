# SPDX-License-Identifier: Apache-2.0

"""#6302, #6661: reopen, once at upgrade, the patch cases the unaffected-close pass resolved on a wrong read.

Before #6302 the unaffected-close pass (:mod:`app.services.ctem_case_unaffected_close`, #5772)
resolved an operating system patch case (``windows_11``, ``Windows 11 Version 25H2``) ``not_relevant``
with every member "not affected, product not seen": the patch case read never compared the assets'
OS build with the fix, and the pass never asked whether the source still reported the finding open.
Before #6661 it did not read the product under the name the scope gate had verified, and it closed over a
scoping or a check that holds an agent's not-relevant close.

This repair finds the resolved, non-demo patch cases whose last state event is that system close
(evidence :data:`ctem_case_unaffected_close.EVIDENCE`), decides their closed members again with the
rule of today (:func:`ctem_case_unaffected_close.decide_case`: the OS build read, an open finding at
the source counts as exposure), and reopens the case to :func:`ctem_case_status.reopen_target` with
those members when one of them is exposed now, or when the close is held today
(:func:`ctem_case_unaffected_close.close_hold`). Any other case stays closed: no silent re-close, no silent
reopen; so does one with a decision answered since the close. One history line names the re-read, its reason
and the exposed members. Idempotent: a reopened case is no longer resolved. Bounded: at most
:data:`REPAIR_LIMIT` cases per call, candidates read in keyset batches.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a
time (an advisory lock), with a Redis marker (``ctem_upgrade_repairs``), and logs the count.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6661"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:unaffected-close-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-unaffected-close-repair"
#: Most cases one call reopens.
REPAIR_LIMIT = 200
#: Candidate cases read per keyset batch.
CANDIDATE_BATCH = 500
#: Most calls one boot pass makes (each commits), a guard against a loop that never ends.
_MAX_ROUNDS = 200
#: The reason of the reopen, on the state event and on each reopened member: a member is exposed, else what holds
#: the close.
REOPEN_REASON = "closed by the platform as no member affected, re-read since: {why}"
MEMBER_EXPOSED = "a member is exposed"


def _signal_id(issue: str | None) -> uuid.UUID | None:
    prefix = "signal:"
    if not issue or not issue.startswith(prefix):
        return None
    try:
        return uuid.UUID(issue[len(prefix) :])
    except ValueError:
        return None


async def reopen_wrong_unaffected_closes(
    db: AsyncSession, *, events: Any = None, now: datetime | None = None, after: Any = None
) -> tuple[int, int, Any]:
    """Re-decide the cases the unaffected-close pass resolved; ``(reopened, read, last id read)``. The caller commits."""
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_status as case_status
    from app.services import ctem_case_unaffected_close as close
    from app.services.ctem.cases import case_topics
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events
    from app.services.ctem.scoping import case_history, open_cases, pending_events
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    now = now or datetime.now(UTC)
    reopened = read = 0
    last_id = after
    cache: dict[uuid.UUID, int] = {}
    async for case_id in _candidates(db, after):
        if reopened >= REPAIR_LIMIT:
            break
        last_id = case_id
        read += 1
        last = (
            await db.execute(
                select(CtemCaseEvent)
                .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "state")
                .order_by(CtemCaseEvent.at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if (
            last is None
            or last.to_value != "resolved"
            or last.actor != SYSTEM_ACTOR
            or not str(last.reason or "").startswith(close.EVIDENCE)
        ):
            continue
        closed_issues = [
            issue
            for (issue,) in (
                await db.execute(
                    select(CtemCaseEvent.issue).where(
                        CtemCaseEvent.case_id == case_id,
                        CtemCaseEvent.kind == "issue_closed",
                        CtemCaseEvent.evidence == close.EVIDENCE,
                    )
                )
            ).all()
        ]
        ids = [sid for issue in closed_issues if (sid := _signal_id(issue)) is not None]
        if not ids:
            continue
        signals = list((await db.execute(select(CtemSignal).where(CtemSignal.id.in_(ids)))).scalars().all())
        if not signals:
            continue
        case = await open_cases.locked_case(db, case_id)
        if case is None or case.state != "resolved" or case.resolution_kind != close.RESOLUTION:
            continue
        try:
            async with db.begin_nested():
                rows = await close.case_history(db, case_id)
                if any(r.kind == "gate" and r.to_value == "answered" and r.at > last.at for r in rows):
                    continue
                stale_days = await close._stale_days(db, case.organization_id, cache)
                verdicts = await close.decide_case(db, case, signals, now=now, stale_days=stale_days)
                # #6772: a case closed over a device with no software listed is left for a person, never reopened here.
                exposed = [v for v in verdicts if v.verdict == close.EXPOSED and not v.never_read]
                why = MEMBER_EXPOSED if exposed else await close.close_hold(db, case, rows, verdicts, now=now)
        except Exception:  # one case never stops the pass
            logger.warning("CTEM unaffected-close repair: case %s not re-read", case_id, exc_info=True)
            continue
        if why is None:
            continue
        reason = REOPEN_REASON.format(why=why)
        evidence = "; ".join(v.line for v in exposed or verdicts)[:4000]
        db.add(case_history.transition(case, case_status.reopen_target(case), now, reason=reason, evidence=evidence))
        case.resolution_kind = None
        wanted = {str(s.id) for s in signals}
        members = (
            (
                await db.execute(
                    select(CtemCaseIssue).where(
                        CtemCaseIssue.case_id == case_id,
                        CtemCaseIssue.source == SIGNAL_SOURCE,
                        CtemCaseIssue.external_id.in_(wanted),
                        CtemCaseIssue.open.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        for member in members:
            member.open = True
            db.add(
                case_events.case_event(
                    case.id,
                    SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                    reason=reason,
                )
            )
        reopened += 1
        logger.info("CTEM case %s reopened: %s, %d exposed member(s)", case.id, why, len(exposed))
        if events is not None:
            events.add(
                case_topics.CASE_REOPENED,
                pending_events.case_data(case),
                pending_events.event_id_of(case_topics.CASE_REOPENED, case, f"{UPGRADE_REPAIR_VERSION}:{last.id}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if reopened:
        await db.flush()
    return reopened, read, last_id


async def _candidates(db: AsyncSession, after: Any) -> AsyncIterator[Any]:
    """Every resolved ``not_relevant`` non-demo patch case with a system unaffected-close resolve, by id."""
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.services import ctem_case_unaffected_close as close
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    while True:
        query = (
            select(CtemCaseEvent.case_id)
            .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
            .where(
                CtemCaseEvent.kind == "state",
                CtemCaseEvent.to_value == "resolved",
                CtemCaseEvent.actor == SYSTEM_ACTOR,
                CtemCaseEvent.reason.like(close.EVIDENCE + "%"),
                CtemCase.state == "resolved",
                CtemCase.resolution_kind == close.RESOLUTION,
                CtemCase.remediation_kind == "patch",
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
        logger.warning("CTEM unaffected-close repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM unaffected-close repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """:func:`reopen_wrong_unaffected_closes` once per repair version, one replica at a time. Never raises."""
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish
    from app.services.ctem.scoping import pending_events

    totals = {"cases_read": 0, "cases_reopened": 0}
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
                after: Any = None
                for _ in range(_MAX_ROUNDS):
                    events = pending_events.PendingEvents()
                    async with async_session() as db:
                        count, read, after = await reopen_wrong_unaffected_closes(db, events=events, after=after)
                        await db.commit()
                    await case_publish.publish_pending(events)
                    totals["cases_reopened"] += count
                    totals["cases_read"] += read
                    if count < REPAIR_LIMIT:
                        await _mark_upgrade_done()
                        break
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM unaffected-close repair %s at upgrade: %s", UPGRADE_REPAIR_VERSION, totals)
    except Exception as exc:
        logger.error("CTEM unaffected-close repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "MEMBER_EXPOSED",
    "REOPEN_REASON",
    "UPGRADE_REPAIR_VERSION",
    "reopen_wrong_unaffected_closes",
    "run_upgrade_repair",
]
