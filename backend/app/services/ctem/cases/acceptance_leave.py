# SPDX-License-Identifier: Apache-2.0

"""#7356: what a new acceptance covers leaves the open case of an update that still has other work.

The case of one update works many flaws. The risk of one of them accepted, its signals leave the case and are held on
the acceptance until it ends, and the case goes on with the others. A case the acceptance covers
whole stays as it is: closing it is the decision of its own card.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import OPEN_STATES, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_merge, case_title_count
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import acceptance_reach, accepted_sightings, fix_resolution, named_updates, open_cases
from app.services.ctem.scoping.pending_events import PendingEvents
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

#: What the history of the case says of each signal that left.
ACCEPTED_NOTE = "its risk is accepted: it leaves this case, which goes on with the others"


async def leave_open_cases(
    db: AsyncSession, row: CtemAcceptedRisk, *, now: datetime, events: PendingEvents | None = None
) -> int:
    """Take what the entry *row* covers from the open cases of an update; how many signals left. The caller commits."""
    if ledger.status_of(row, now) != "active":
        return 0
    await db.flush()
    reached, _ = await acceptance_reach.reach(db, row.organization_id, row.vertical, ledger.entry_of(row), now=now)
    by_case: dict[uuid.UUID, list[Any]] = {}
    for signal in reached:
        if signal.case_id is not None:
            by_case.setdefault(signal.case_id, []).append(signal)
    left = 0
    for case_id in sorted(by_case):
        case = await open_cases.locked_case(db, case_id)
        if case is None or case.state not in OPEN_STATES or case.demo or not named_updates.update_keys(case):
            continue
        members = await db.execute(
            select(CtemCaseIssue.source, CtemCaseIssue.external_id).where(
                CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True)
            )
        )
        leaving = {str(signal.id) for signal in by_case[case_id]}
        if all(source == SIGNAL_SOURCE and ref in leaving for source, ref in members):
            continue
        await _leave(db, case, by_case[case_id], now=now)
        left += len(leaving)
        if events is not None:
            events.verticals.add(case.vertical)
            events.frame(case, "issue_closed", now)
    return left


async def _leave(db: AsyncSession, case: Any, signals: list[Any], *, now: datetime) -> None:
    gone = {signal.id for signal in signals}
    flaws = {cve for signal in signals for cve in case_keys.signal_cves(signal)}
    staying = await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id, CtemSignal.id.not_in(gone)))
    flaws -= {cve for signal in staying.scalars() for cve in case_keys.signal_cves(signal)}
    # The key of a flaw goes with its last signal, so the case no longer names it.
    case.keys = [key for key in case.keys or [] if case_keys.cve_of_key(key) not in flaws]
    notes = {signal.id: f"{signal.subject_label or signal.subject_ref}: {ACCEPTED_NOTE}" for signal in signals}
    await case_merge.send_back(db, case, signals, now=now, notes=notes)
    for signal in signals:
        if signal.state == "new":  # The gate waits for a read of the source; the acceptance does not.
            fix = fix_resolution.fix_of(signal)
            await accepted_sightings.hold_on_accepted(db, signal, fix, vertical=case.vertical, now=now)
    await case_title_count.follow_devices(db, case, now=now)
