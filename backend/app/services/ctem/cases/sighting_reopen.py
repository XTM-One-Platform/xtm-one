# SPDX-License-Identifier: Apache-2.0

"""Reopening a case a passed check closed, when a source lists a device that check left out (#7279)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.user import User
from app.services.ctem.assets import case_check_evidence, case_devices
from app.services.ctem.cases import case_asset_table, case_status, opening_budget, pass_coverage
from app.services.ctem.cases.case_topics import CASE_REOPENED
from app.services.ctem.risks.accepted_risks import person_id
from app.services.ctem.scoping import case_history, open_cases, pending_events

logger = logging.getLogger(__name__)

#: The reason of such a reopening, before the devices.
LISTED_AGAIN = "listed again since the check that closed the case, which did not name it"


async def reopen_on_sighting(
    db: AsyncSession, signal: CtemSignal, *, events: pending_events.PendingEvents | None = None
) -> bool:
    """Reopen the case of *signal* when the pass that closed it left out a device a source lists since (#7279).

    Only a case closed by a check that names devices, and by no person: the devices it names stay covered. Each case
    takes one token of the per-minute opening budget, so a sync that lists many of them starts no burst of runs; the
    next sighting reopens the others. Once open, a case has nothing more to reopen. The caller commits.
    """
    if signal.state != "case_opened" or signal.case_id is None:
        return False
    try:
        case = await db.get(CtemCase, signal.case_id)
        # Most sightings stop here: their case is open, or no pass closed it.
        if case is None or case.demo or case.state not in ("resolved", "mitigated_watching"):
            return False
        if not any(pass_coverage.proves(v, mitigation=True) for v in case.validations or []):
            return False
        async with db.begin_nested():
            left = await _listed_since_close(db, case, signal)
            if not left or not await opening_budget.take_opening_token(case.vertical):
                return False
            closed_at = case.state_since
            if (
                await open_cases.locked_case(db, case.id) is None
                or case.state in OPEN_STATES
                or case.state_since != closed_at
            ):
                return False
            now = datetime.now(UTC)
            said = pass_coverage.device_list(pass_coverage.left_open(left, held=False))
            why = f"{LISTED_AGAIN}: {said}"
            target = case_status.reopen_target(case)
            # #7343: the devices the check names keep their proof.
            db.add(case_history.transition(case, target, now, reason=why[:500], devices=left))
            case.resolution_kind = None
            await db.flush()
    except Exception:  # a sighting is recorded whatever happens here; the next one is read again
        logger.warning("CTEM #7279: sighting %s not read against its closed case", signal.id, exc_info=True)
        return False
    logger.info("CTEM case %s reopened: %s", case.id, why)
    if events is not None:
        event_id = pending_events.event_id_of(CASE_REOPENED, case, now.isoformat())
        events.add(CASE_REOPENED, pending_events.case_data(case), event_id)
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)
    return True


async def _listed_since_close(db: AsyncSession, case: CtemCase, signal: CtemSignal) -> list[str] | None:
    """The devices the pass that closed *case* left out and a source lists since, ``None`` when there is none."""
    if str(signal.source_provider or "").lower() in case_devices.NAMES_NO_ASSET:
        return None
    newest = (
        select(CtemCaseEvent)
        .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "state")
        .order_by(CtemCaseEvent.at.desc())
        .limit(1)
    )
    close = (await db.execute(newest)).scalars().first()
    entry = (
        pass_coverage.closing_pass(case.validations, close.evidence) if close and close.to_value == case.state else None
    )
    if close is None or entry is None or not any(pass_coverage.names_of(entry)):
        return None
    since = str(entry["at"])
    if not case_check_evidence.is_before(since, (signal.observed_at or signal.last_seen_at).isoformat()):
        return None
    actor = person_id(close.actor)
    if actor is not None and await db.scalar(select(User.id).where(User.id == actor)) is not None:
        return None
    devices = await case_asset_table.device_rows(db, case, sighted=signal.id)
    named = await case_asset_table.named_by(db, case.organization_id, devices or [], entry)
    if not named and not pass_coverage.names_a_device(entry):
        return None
    return [
        d.name
        for d in devices or []
        if d.exposed and d.name not in named and case_check_evidence.is_before(since, d.seen)
    ]
