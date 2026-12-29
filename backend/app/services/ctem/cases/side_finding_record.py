# SPDX-License-Identifier: Apache-2.0

"""Recording the findings met beside a case."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.services.ctem.cases import case_publish, signal_admission, signal_record
from app.services.ctem.cases import case_side_findings as ctem_case_side_findings
from app.services.ctem.core import system_actor
from app.services.ctem.signals import signals

logger = logging.getLogger(__name__)


async def record(
    db: AsyncSession,
    case: Any,
    finding: ctem_case_side_findings.SideFinding,
    *,
    actor: str,
    now: datetime,
    recorded_via: str = "listener",
    agent_id: str | None = None,
    recorded_by: str | None = None,
    pending: list[Any] | None = None,
    held: Any | None = None,
    report: list[dict[str, Any]] | None = None,
) -> tuple[Any, str | None]:
    """Record *finding* as a signal and write its history event; ``(event, why not recorded)``.

    #6375: a ``blind_spot`` finding the #4803 premise check refuses is written :data:`REFUSED_PREMISE`, a
    verdict the close guard never retries; *why* still carries the reason. *report* collects one
    :func:`outcome_of` per call for the write's response.

    The record runs in a savepoint: a refusal leaves the event :data:`UNRECORDED` with the reason, for
    the next close to record. A signal kept for the replay at resume (#2821) counts as recorded.
    *pending* collects the case events to raise after the caller's commit. *held* is the finding's
    :data:`UNRECORDED` event a retry starts from: a retry that fails again refreshes its reason instead
    of adding one more event, so a held close retried daily keeps one event per finding.

    *recorded_by* (#5723) is the person the signal is recorded for (the user an agent's tool acts for),
    whose OpenCTI and OpenCRQ access the scope gate reads with; *actor* (the agent) stays the actor of the
    history event and *agent_id* goes to ``recorded_by_agent_id``. Without it the signal is recorded for
    *actor*, as before.
    """
    why: str | None = None
    ref: str | None = None
    opened: Any = None
    joined: dict[str, Any] | None = None
    refused = False
    decided: dict[str, Any] | None = None
    # #5572: a device finding of a vulnerability path keeps the CVE of the case it was found on.
    finding = ctem_case_side_findings.inherited(finding, case)
    try:
        async with db.begin_nested():
            row, created = await signal_record.record_signal(
                db,
                organization_id=case.organization_id,
                signal=ctem_case_side_findings.signal_input(finding, case_id=case.id),
                recorded_via=recorded_via,
                recorded_by=recorded_by or actor or system_actor.SYSTEM_ACTOR,
                now=now,
                recorded_by_agent_id=agent_id,
                # #6375: a side finding is a claim an agent or a person wrote: the #4803 premise check
                # applies whatever the intake, a close guard's or a sweep's retry included.
                check_premise=True,
            )
            ref = f"{ctem_case_side_findings.SIGNAL_REF}:{row.id}"
            # #6416: a re-sighting names the case it joined (read before the gate moves it), so the agent can split it.
            joined = None if created else await ctem_case_side_findings.joined_case(db, row)
            earlier = None if created else getattr(row, "decision", None)
            outcome = await signal_admission.evaluate_after_record(db, row, created=created)
            opened = getattr(row, "case_id", None)
            decided = ctem_case_side_findings.gate_answer(row, earlier)
            if pending is not None:
                pending.append(outcome)
    except signals.SignalIntakePausedError as exc:
        if not exc.kept:
            why = str(exc)
    except signals.SignalPremiseRefusedError as exc:
        why, refused = str(exc), True
    except signals.SignalError as exc:
        why = str(exc)
    if why and held is not None and getattr(held, "to_value", None) == ctem_case_side_findings.UNRECORDED:
        held.evidence = why[:2000]
        if refused:
            held.to_value = ctem_case_side_findings.REFUSED_PREMISE
        event = held
    else:
        event = ctem_case_side_findings._event(case.id, actor, finding, now=now, ref=ref, why=why, refused=refused)
        db.add(event)
    if report is not None:
        report.append(
            ctem_case_side_findings.outcome_of(
                finding, ref=ref, case_id=opened, why=why, refused=refused, joined=joined, decided=decided
            )
        )
    return event, why


async def record_pending_before_close(
    db: AsyncSession,
    case: Any,
    *,
    actor: str,
    now: datetime,
    pending: list[Any] | None = None,
    recorded_by: str | None = None,
    agent_id: str | None = None,
    recorded_via: str = "listener",
    report: list[dict[str, Any]] | None = None,
) -> list[str]:
    """The close guard (#4994): record every side finding of *case* not recorded yet; the ones that still fail.

    Answers one line per finding that could not be recorded: the caller holds the close on it
    (a person's or an agent's close is refused with the lines, the sweep proposes the close).
    *recorded_by* and *agent_id* as :func:`record` (#5723): an agent's close records for its user.
    *recorded_via* (#6375) is the closer's intake: ``tool`` for an agent, ``api`` for a person, the sweep's
    own. A finding the #4803 premise check refuses is a verdict: written, never a failure, never a hold.
    *report* collects each finding's outcome for the close's response.
    """
    waiting = ctem_case_side_findings._held(await ctem_case_side_findings.history_of(db, case.id))
    failed: list[str] = []
    for finding, held in waiting:
        event, why = await record(
            db,
            case,
            finding,
            actor=actor,
            now=now,
            pending=pending,
            held=held,
            recorded_by=recorded_by,
            agent_id=agent_id,
            recorded_via=recorded_via,
            report=report,
        )
        if why and getattr(event, "to_value", None) != ctem_case_side_findings.REFUSED_PREMISE:
            failed.append(f"{finding.subject} ({finding.trigger_path}): {why}")
    return failed


async def backfill(
    db: AsyncSession,
    *,
    dry_run: bool,
    now: datetime | None = None,
    days: int = ctem_case_side_findings.BACKFILL_DAYS,
    pending: list[Any] | None = None,
) -> dict[str, int]:
    """Record the side findings marked in the notes of the cases closed in the last *days*; the counts.

    Idempotent: a finding whose subject the case already holds as a ``side_finding`` event is skipped,
    and the signal's dedupe key joins a subject recorded elsewhere. The caller commits.
    """
    from app.models.ctem_case import CLOSED_STATES, CtemCase, CtemCaseEvent

    now = now or datetime.now(UTC)
    counts = {"cases_read": 0, "findings_found": 0, "already_held": 0, "recorded": 0, "unrecorded": 0}
    cases = (
        await db.execute(
            select(CtemCase).where(
                CtemCase.state.in_(CLOSED_STATES), CtemCase.state_since >= now - timedelta(days=days)
            )
        )
    ).scalars()
    for case in list(cases):
        counts["cases_read"] += 1
        read = (
            await db.execute(
                select(CtemCaseEvent)
                .where(
                    CtemCaseEvent.case_id == case.id,
                    CtemCaseEvent.kind.in_(("note", ctem_case_side_findings.EVENT_KIND)),
                )
                .order_by(CtemCaseEvent.at.asc())
            )
        ).scalars()
        events = list(read)
        held = {ctem_case_side_findings._identity(f) for e in events if (f := ctem_case_side_findings.finding_of(e))}
        for event in events:
            if event.kind != "note":
                continue
            for finding in ctem_case_side_findings.marked_findings(event.reason or ""):
                counts["findings_found"] += 1
                if ctem_case_side_findings._identity(finding) in held:
                    counts["already_held"] += 1
                    continue
                held.add(ctem_case_side_findings._identity(finding))
                if dry_run:
                    continue
                _, why = await record(db, case, finding, actor="system", now=now, pending=pending)
                counts["unrecorded" if why else "recorded"] += 1
    return counts


async def run_upgrade_repair() -> dict[str, int]:
    """#4994: the backfill once per repair version, a dry run logged first, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals: dict[str, int] = {}
    pending: list[Any] = []
    try:
        if await ctem_case_side_findings._marker(write=False):
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": ctem_case_side_findings._UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    planned = await backfill(db, dry_run=True)
                    logger.info("CTEM #4994 side-finding backfill, dry run: %s", planned)
                    await db.rollback()
                if planned.get("findings_found", 0) - planned.get("already_held", 0) > 0:
                    async with async_session() as db:
                        totals = await backfill(db, dry_run=False, pending=pending)
                        await db.commit()
                    for outcome in pending:
                        await case_publish.publish_pending(outcome)
                else:
                    totals = planned
                await ctem_case_side_findings._marker(write=True)
            finally:
                await lock_db.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:key))"),
                    {"key": ctem_case_side_findings._UPGRADE_LOCK_KEY},
                )
        logger.info("CTEM #4994 side-finding backfill at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM side-finding backfill at upgrade not run: %s", format_exception_message(exc))
    return totals
