# SPDX-License-Identifier: Apache-2.0

"""Reopening the members a source reopened."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_asset_table, case_status, case_topics, source_closed
from app.services.ctem.cases import case_issue_fold as issue_fold
from app.services.ctem.cases import cases as rules
from app.services.ctem.core.check_results import RESCAN_KIND
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, close_reasons
from app.services.ctem.scoping import acceptance_restore, advisory_members, case_history, pending_events
from app.services.ctem.scoping import open_cases as ctem_open_cases
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

logger = logging.getLogger(__name__)


#: The reason a member reopens on when its source reopens the object (#4363).
REOPENED_AT_SOURCE = "reopened at source"


async def _closed_by_source(db: AsyncSession, case: CtemCase) -> bool:
    """Whether *case* is resolved by a source close (#4363): the platform's provider re-scan, nothing else.

    The newest state event moved it to ``resolved`` as the system, and the newest validation
    entry is a passing :data:`~app.services.ctem.core.check_results.RESCAN_KIND`. A person's close (accepted risk, a resolve by hand)
    or a check that proved the fix is never undone by a source reopening its object. #6858: a case whose findings the
    source ignored or deleted has no such entry; its state event says it closed at source.
    """
    if case.state != "resolved":
        return False
    validations = [v for v in (case.validations or []) if isinstance(v, dict)]
    rescan = bool(validations) and validations[-1].get("kind") == RESCAN_KIND
    unfixed = case.resolution_kind == rules.CLOSED_AT_SOURCE_KIND
    if not unfixed and not (rescan and validations[-1].get("result") == "passed"):
        return False
    last = (
        await db.execute(
            select(CtemCaseEvent)
            .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "state")
            .order_by(CtemCaseEvent.at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if last is None or last.to_value != "resolved" or last.actor != SYSTEM_ACTOR:
        return False
    return not unfixed or str(last.evidence or "").startswith(close_reasons.SOURCE_CLOSE)


async def reopen_signal_members(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    external_id: str,
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
    note: str | None = None,
    source_closed_only: bool = False,
) -> int:
    """The source reopened its object: reopen the closed case members of its signals (#4363).

    The mirror of :func:`close_signal_members`. Each closed member a signal recorded
    for *external_id* holds is set open again with an ``issue_reopened`` event whose
    reason is *note* (the delivery). A case resolved by a source close
    (:func:`_closed_by_source`) reopens to ``case_status.reopen_target`` and
    raises ``ctem_case.reopened``; any other closed case (accepted risk, a person's
    resolve) keeps its state, the member counting under ``open_at_source_count``. A
    member already open writes nothing. *source_closed_only* (#6632, a sync that lists the object again): a member
    whose newest close is not a source close (a person's, another module's) stays closed. How many members
    reopened. The caller commits.
    """
    if not (provider or "").strip() or not (external_id or "").strip():
        return 0
    now = now or datetime.now(UTC)
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.source_external_id == external_id,
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    reopened = 0
    for signal in signals:
        case_id = signal.case_id
        if case_id is None:
            continue
        issue_fold.mark_source_state(signal, closed_at=None)
        # #6580: a signal folded into a member reopens that member.
        member = await advisory_members.member_of(db, signal)
        if member is None or member.open:
            continue
        case = await ctem_open_cases.locked_case(db, case_id)
        if case is None:
            continue
        if source_closed_only and not await source_closed.closed_by_source(db, member):
            continue
        member.open = True
        reopened += 1
        reason = (note or f"{REOPENED_AT_SOURCE}: {provider} {external_id}")[:300]
        db.add(
            case_events.case_event(
                case_id,
                SYSTEM_ACTOR,
                "issue_reopened",
                now,
                issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                reason=reason,
            )
        )
        if case.state in OPEN_STATES or not await _closed_by_source(db, case):
            await db.flush()
            continue

        if await acceptance_restore.restore(db, case, now=now, events=events):
            # #6841: accepted until a date a person gave, and nothing new: the same acceptance goes on.
            await db.flush()
            continue
        # #7343: the devices of the case the source says nothing new of keep their proof.
        about = await case_asset_table.names_of_signals(db, case, {str(signal.id)})
        db.add(case_history.transition(case, case_status.reopen_target(case), now, reason=reason, devices=about))
        case.resolution_kind = None
        logger.info("CTEM case %s reopened: %s", case.id, reason)
        if events is not None:
            events.add(
                case_topics.CASE_REOPENED,
                pending_events.case_data(case),
                pending_events.event_id_of(
                    case_topics.CASE_REOPENED, case, f"source-reopen:{signal.id}:{now.isoformat()}"
                ),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
        await db.flush()
    return reopened
