# SPDX-License-Identifier: Apache-2.0

"""Putting a case back when its acceptance no longer holds."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.risks import accepted_risk_fixed as ctem_accepted_risk_fixed

if TYPE_CHECKING:
    from app.services.ctem.risks.accepted_risks import Reading

logger = logging.getLogger(__name__)


async def left_open(
    db: AsyncSession, case: CtemCase, *, now: datetime, checked: bool = False, inventory: bool = False
) -> str | None:
    """What *case* was accepted for that is not proven fixed, ``None`` when nothing is left.

    *checked*: a conclusive check proves the members no source reports on (a control, an exposure), but never one its
    source still lists. *inventory*: the inventory proves the source issues, open at source for a version nobody runs.
    """
    from app.services.ctem.risks.accepted_risks import source_issue_of
    from app.services.ctem.scoping.same_upgrade import other_fix
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    row = await ctem_accepted_risk_fixed.newest_entry(db, case.id)
    if row is None:
        return "its accepted risk is not in the ledger yet"
    members = list((await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars())
    if not inventory and any(m.open and m.source != SIGNAL_SOURCE for m in members):
        return "an issue of the case is open at source"
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    waiting = {m.external_id for m in members if m.open and m.source == SIGNAL_SOURCE}
    # The signal of a source issue follows its issue, a member of its own.
    issues = {f"{m.source}:{m.external_id}" for m in members if m.source != SIGNAL_SOURCE}
    waiting -= {str(s.id) for s in signals if source_issue_of(s) in issues}
    if waiting and not checked:
        return "a finding of the case is open"
    # #6828: a check of this fix proves nothing about a finding of another one.
    if any(str(s.id) in waiting and other_fix(s, case) for s in signals):
        return "a finding of another fix is open on the case"
    if "open" in (await ctem_accepted_risk_fixed.source_states(db, signals, case)).values():
        return "a finding of the case is open at its source"
    return await _held_open(db, case, row, now=now)


async def _held_open(db: AsyncSession, case: CtemCase, row: CtemAcceptedRisk, *, now: datetime) -> str | None:
    """A signal the entry *row* holds off every case that is not fixed at its source.

    A signal two entries only hold together counts for both; one that others hold without *row* does not.
    """
    from app.services.ctem.risks import accepted_risks as ledger
    from app.services.ctem.risks.accepted_risk_edit import _held_signals
    from app.services.ctem.scoping import acceptance_cover

    entry = ledger.entry_of(row)
    own = {str(row.id), str(case.id)}
    named: list[tuple[CtemSignal, bool]] = []
    async for signal in _held_signals(db, row.organization_id, true()):
        params = (signal.decision or {}).get("reason_params")
        recorded = isinstance(params, dict) and bool(own & {params.get("entry_id"), params.get("case_id")})
        if recorded or ledger.names_flaw_of(entry, signal):
            named.append((signal, recorded))
    if not named:
        return None
    states = await ctem_accepted_risk_fixed.source_states(db, [signal for signal, _ in named], case)
    others = [
        e for e in await ledger.entries_in_force(db, row.organization_id, row.vertical, now=now) if e.id != row.id
    ]
    for signal, recorded in named:
        if states.get(signal.id) == "fixed":
            continue
        if not recorded:
            alone = await acceptance_cover.covering(db, signal, vertical=row.vertical, now=now, entries=(entry,))
            if not alone.held:
                without = await acceptance_cover.covering(db, signal, vertical=row.vertical, now=now, entries=others)
                if without.held and not without.unread:
                    continue
        return "a finding its accepted risk holds is not fixed at its source"
    return None


def _put_back(db: AsyncSession, case: CtemCase, row: CtemAcceptedRisk, *, now: datetime, events: Any = None) -> None:
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import accepted_risks as ledger
    from app.services.ctem.scoping import case_history

    row.ended_at, row.recheck_at = None, row.expires_at
    ledger._log(row, "edited", actor=SYSTEM_ACTOR, at=now, reason=ctem_accepted_risk_fixed.RESTORED)
    ledger._forget(db)
    db.add(case_history.transition(case, ctem_accepted_risk_fixed.ACCEPTED, now, reason=ctem_accepted_risk_fixed.RESTORED))
    case.resolution_kind = None
    case.accepted_reason, case.accepted_until = row.reason, row.expires_at
    logger.info("CTEM #6841: case %s is accepted again under entry %s", case.id, row.id)
    if events is not None:
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)


async def restore(db: AsyncSession, case: CtemCase, *, now: datetime, events: Any = None) -> bool:
    """Put a resolved *case* whose finding is open again back under its accepted risk; whether it was.

    Every open member must be what the entry covers, and no signal of the case may bring a new fact. Otherwise the
    caller reopens the case as any other. The members are already set open; the caller holds the row and commits.
    """
    from app.services.ctem.risks import accepted_risks as ledger
    from app.services.ctem.scoping import acceptance_cover
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    row = await ctem_accepted_risk_fixed.newest_entry(db, case.id)
    if row is None or not ctem_accepted_risk_fixed._restorable(row, case, now):
        return False
    entry = ledger.entry_of(row)
    await db.flush()
    members = (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars()
    back = {(m.source, m.external_id) for m in members if m.open}
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    if not all(ledger.weighs(entry, signal) for signal in signals):
        return False
    issues = {issue for item in entry.items for issue in item.issues}
    if any(source != SIGNAL_SOURCE and f"{source}:{ref}" not in issues for source, ref in back):
        return False
    for signal in signals:
        if (SIGNAL_SOURCE, str(signal.id)) not in back or ledger.source_issue_of(signal) in issues:
            continue
        reading = await acceptance_cover.covering(db, signal, vertical=row.vertical, now=now, entries=(entry,))
        if not reading.held or reading.unread:
            return False
    _put_back(db, case, row, now=now, events=events)
    return True


async def restore_for(db: AsyncSession, signal: CtemSignal, *, vertical: str, now: datetime) -> Reading | None:
    """Restore the entry that ended as fixed and covers *signal*, about to open or join a case; what holds it then.

    A signal of no case yet: a new sighting of the flaw, or one the entry held. ``None`` when no such entry covers it.
    When the devices could not be compared the answer says so and nothing is restored: the signal waits.
    """
    from app.services.ctem.risks import accepted_risks as ledger
    from app.services.ctem.scoping import acceptance_cover, open_cases

    risk = CtemAcceptedRisk
    found = await db.execute(
        select(risk)
        .join(CtemCase, CtemCase.id == risk.case_id)
        .where(
            risk.organization_id == signal.organization_id,
            risk.vertical == vertical,
            risk.ended_at.is_not(None),
            or_(risk.expires_at.is_(None), risk.expires_at > now),
            CtemCase.state == "resolved",
            CtemCase.state_since == risk.ended_at,
        )
        .order_by(risk.created_at, risk.id)
    )
    ended = [row for row in found.scalars() if ctem_accepted_risk_fixed.ended_as_fixed(row)]
    if not ended or (await ctem_accepted_risk_fixed.source_states(db, [signal])).get(signal.id) in ctem_accepted_risk_fixed._SETTLED:
        return None
    for row in ended:
        reading = await acceptance_cover.covering(db, signal, vertical=vertical, now=now, entries=(ledger.entry_of(row),))
        if not reading.held:
            continue
        if reading.unread:
            return reading
        case = await open_cases.locked_case(db, row.case_id) if row.case_id is not None else None
        if case is None or not ctem_accepted_risk_fixed._restorable(row, case, now):
            continue
        _put_back(db, case, row, now=now)
        await db.flush()
        return reading
    return None
