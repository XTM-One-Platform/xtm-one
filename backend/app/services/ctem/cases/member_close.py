# SPDX-License-Identifier: Apache-2.0

"""Closing the members of a case."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import signal_facts
from app.services.ctem.cases import (
    acceptance_settle,
    case_topics,
    close_cancel,
    close_hold,
    coverage_cases,
    coverage_titles,
    first_measurement,
    validation_record,
)
from app.services.ctem.cases import case_issue_fold as issue_fold
from app.services.ctem.cases import cases as rules
from app.services.ctem.core.check_results import RESCAN_KIND
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import advisory_members, case_history, control_signals, pending_events
from app.services.ctem.scoping import open_cases as ctem_open_cases
from app.services.ctem.signals.case_link import SIGNAL_SOURCE


async def close_signal_members(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    external_id: str,
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
    note: str | None = None,
    state: str = "fixed",
) -> int:
    """The source closed its object: close the case members of the signals it recorded for it.

    How many members were closed. A case whose last open member closes is
    resolved on a passing provider re-scan reference (:func:`record_validation`,
    kind :data:`~app.services.ctem.core.check_results.RESCAN_KIND`), so the proof rule and the events stay those of
    any validation. A case already closed, or with members still open, only
    records the closed member. #6580: a member other signals folded into closes once
    the source closed every one of them; until then a note says how many it waits for. *note* (#4207): the evidence the close read (the
    version pinned and the commit), written on the event and the validation. #6858: *state* is what the object became;
    one ignored or deleted proves no fix, so a case that closes with it is resolved ``closed_at_source``, with no
    validation, and an accepted risk stays. The caller commits.
    """
    if not (provider or "").strip() or not (external_id or "").strip():
        return 0
    now = now or datetime.now(UTC)
    if note is None and state != "fixed":
        note = f"closed at source, {state} there: {provider} {external_id}"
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
    closed = 0
    # Each signal is marked first: two of one source object may stand behind one member (#6580).
    fresh = {s.id for s in signals if not (s.decision or {}).get(signal_facts.CLOSED_AT_SOURCE)}
    for signal in signals:
        issue_fold.mark_source_state(signal, closed_at=now, state=state)
    await db.flush()
    for signal in signals:
        case_id = signal.case_id
        if case_id is None:
            continue
        # The case lock first: two folded signals closing at once must each see the other's mark.
        await ctem_open_cases.locked_case(db, case_id)
        member = await advisory_members.member_of(db, signal)
        if member is None or not member.open:
            continue
        waiting = await issue_fold.open_at_source(db, member)
        if waiting:
            if signal.id in fresh:
                reason = (
                    f"closed at source: {provider} {external_id}; {waiting} finding(s) of the same issue still open"
                )
                db.add(
                    case_events.case_event(
                        case_id,
                        SYSTEM_ACTOR,
                        "note",
                        now,
                        issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                        reason=reason[:300],
                    )
                )
            continue
        member.open = False
        closed += 1
        db.add(
            case_events.case_event(
                case_id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                reason=(note or f"closed at source: {provider} {external_id}")[:300],
            )
        )
        await db.flush()
        case = await ctem_open_cases.locked_case(db, case_id)
        await settle_case(
            db, case, provider=provider, external_id=external_id, note=note, state=state, events=events, now=now
        )
    return closed


async def settle_case(
    db: AsyncSession,
    case: CtemCase | None,
    *,
    provider: str,
    external_id: str,
    now: datetime,
    note: str | None = None,
    state: str = "fixed",
    events: pending_events.PendingEvents | None = None,
    decisions: bool = True,
) -> None:
    """What the close of a member does to its *case*, locked: resolved when no member is open and nothing holds it.

    The arguments are those of :func:`close_signal_members`; *decisions* is that of ``close_hold.source_close_hold``.
    """
    if case is not None and case.state == "accepted_risk" and state != "fixed":
        return  # #6858: nothing proves the accepted risk is gone
    if case is not None and case.state == "accepted_risk":
        # #6841: what a person accepted as a risk is fixed: the case resolves, the accepted risk ends with it.
        written = note or "closed at source"
        await acceptance_settle.close_if_fixed(
            db, case, now=now, note=written, provider=provider, ref=external_id, events=events
        )
        return
    if case is None or case.state not in OPEN_STATES:
        return
    still_open = (
        await db.execute(
            select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True)).limit(1)
        )
    ).first()
    if still_open is not None:
        return
    # #4493: a source close is the platform's word; a person's open decision or a version
    # still read below the fix keeps the case as it is, the rescan stored inconclusive.
    hold = await close_hold.source_close_hold(db, case, decisions=decisions)
    written = (note or "closed at source")[:300]
    if unfixed := await issue_fold.case_ended_unfixed(db, case.id):
        if hold:
            db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "note", now, reason=f"{hold}: {written}"[:300]))
            return

        if state == "fixed":
            written = f"closed at source, another finding of the case {unfixed} there"
        await acceptance_settle.resolve(
            db, case, now=now, evidence=written, kind=rules.CLOSED_AT_SOURCE_KIND, events=events
        )
        return
    passed_before = any(
        (v.get("provider"), v.get("ref"), v.get("result")) == (provider, external_id, "passed")
        for v in case.validations or ()
        if isinstance(v, dict)
    )
    await validation_record.record_validation(
        db,
        case,
        provider=provider,
        kind=RESCAN_KIND,
        ref=external_id,
        result="passed",
        note=f"{hold}; {written}"[:300] if hold else written,
        conclusive=False if hold else None,
        events=events,
        now=now,
    )
    if hold:
        db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "note", now, reason=f"{hold}: {written}"[:300]))
    elif passed_before and case.state in OPEN_STATES:
        # #6858: closed, reopened and closed again: the same reference is a repeat and moves nothing (#1692).
        await acceptance_settle.resolve(db, case, now=now, evidence=written, events=events)


async def close_first_measured(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    measured_asset_ids: set[str],
    provider: str = "opencrq",
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
) -> int:
    """Close the first-measurement members whose asset OpenCRQ has now measured (#3202); how many closed.

    *measured_asset_ids*: the supporting assets the evidence health pass read in a state
    other than ``never_measured`` (a first measurement booked, the #2461 contract). An asset
    the pass did not read stays open: absence is not a measurement. The member of the
    asset's never-measured signal closes on its case; a roll-up case whose last member
    closes resolves on a passing ``first_measurement`` reference (:func:`record_validation`),
    one with members left is retitled with the count still waiting. The caller commits.
    """
    if not measured_asset_ids:
        return 0
    now = now or datetime.now(UTC)
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.trigger_path == "control_decay",
                    CtemSignal.dedupe_key.like(f"control_decay:{provider}:asset:%:{control_signals.NEVER_MEASURED}:%"),
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    touched: dict[uuid.UUID, list[str]] = {}
    closed = 0
    for signal in signals:
        assets = first_measurement.first_measured_asset_ids(signal)
        if not assets or not set(assets) <= measured_asset_ids or signal.case_id is None:
            continue
        member = (
            await db.execute(
                select(CtemCaseIssue).where(
                    CtemCaseIssue.case_id == signal.case_id,
                    CtemCaseIssue.source == SIGNAL_SOURCE,
                    CtemCaseIssue.external_id == str(signal.id),
                    CtemCaseIssue.open.is_(True),
                )
            )
        ).scalar_one_or_none()
        if member is None:
            continue
        member.open = False
        closed += 1
        db.add(
            case_events.case_event(
                signal.case_id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{SIGNAL_SOURCE}:{signal.id}",
                reason=f"first measurement booked in OpenCRQ: {signal.subject_ref}"[:300],
            )
        )
        touched.setdefault(signal.case_id, []).append(str(signal.subject_ref or ""))
    for case_id, names in touched.items():
        await db.flush()
        case = await ctem_open_cases.locked_case(db, case_id)
        if case is None or case.state not in OPEN_STATES:
            continue
        still_open = (
            await db.execute(
                select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True)).limit(1)
            )
        ).first()
        if still_open is None:
            await validation_record.record_validation(
                db,
                case,
                provider=provider,
                kind=first_measurement.FIRST_MEASUREMENT_KIND,
                ref=f"first-measurement:{now.date().isoformat()}",
                result="passed",
                note=f"every asset measured for the first time ({len(names)} in this pass)",
                events=events,
                now=now,
            )
        else:
            await first_measurement.retitle_first_measurement(db, case)
            if events is not None:
                events.verticals.add(case.vertical)
                events.frame(case, "issue_closed", now)
    return closed


async def close_covered(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    covered_asset_ids: set[str],
    provider: str = "opencrq",
    state: str = "version_unknown",
    reason: str = case_events.COVERED_BY_INVENTORY,
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
) -> int:
    """Close the coverage members whose device the XTM One inventory now covers (#5587); how many closed.

    *covered_asset_ids*: the source's asset ids whose missing fact (the OS version) another
    inventory source holds, or that the source now reads itself (*reason*, #6497). The member of each
    such blind-spot signal closes on its case; a case whose last member closes resolves (``fixed``, its
    work cancelled); one with members left is retitled with the count. The caller commits.
    """
    if not covered_asset_ids:
        return 0
    now = now or datetime.now(UTC)
    # #5600: a covered device's blind spot that opened no case yet (the opening budget, the per-pass
    # cap) is set aside too, else the next case-opening pass opens the cause's case again.
    await coverage_cases.settle_waiting_coverage(
        db,
        organization_id=organization_id,
        provider=provider,
        state=state,
        asset_ids=covered_asset_ids,
        reason=reason,
        now=now,
    )
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.trigger_path == "blind_spot",
                    CtemSignal.dedupe_key.like(f"blind_spot:{provider}:asset:%:{state}:%"),
                    CtemSignal.case_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    touched: set[uuid.UUID] = set()
    closed = 0
    for signal in signals:
        assets = first_measurement.first_measured_asset_ids(signal)
        if not assets or not set(assets) <= covered_asset_ids or signal.case_id is None:
            continue
        member = (
            await db.execute(
                select(CtemCaseIssue).where(
                    CtemCaseIssue.case_id == signal.case_id,
                    CtemCaseIssue.source == SIGNAL_SOURCE,
                    CtemCaseIssue.external_id == str(signal.id),
                    CtemCaseIssue.open.is_(True),
                )
            )
        ).scalar_one_or_none()
        if member is None:
            continue
        member.open = False
        closed += 1
        db.add(
            case_events.case_event(
                signal.case_id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{SIGNAL_SOURCE}:{signal.id}",
                reason=f"{reason}: {signal.subject_ref}"[:300],
            )
        )
        touched.add(signal.case_id)
    for case_id in touched:
        await db.flush()
        case = await ctem_open_cases.locked_case(db, case_id)
        if case is not None and case.state == "accepted_risk":
            await acceptance_settle.close_if_fixed(db, case, now=now, note=reason, events=events)  # #6841
            continue
        if case is None or case.state not in OPEN_STATES:
            continue
        still_open = (
            await db.execute(
                select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True)).limit(1)
            )
        ).first()
        if still_open is None:
            db.add(case_history.transition(case, "resolved", now, reason=reason[:300]))
            case.resolution_kind = "fixed"

            await close_cancel.cancel_on_close(
                db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=now
            )
            if events is not None:
                events.add(
                    case_topics.CASE_RESOLVED,
                    pending_events.case_data(case),
                    pending_events.event_id_of(case_topics.CASE_RESOLVED, case, "covered"),
                )
                events.verticals.add(case.vertical)
                events.frame(case, "state", now)
        else:
            await coverage_titles.retitle_coverage_cause(db, case, now=now)
            if events is not None:
                events.verticals.add(case.vertical)
                events.frame(case, "issue_closed", now)
    return closed
