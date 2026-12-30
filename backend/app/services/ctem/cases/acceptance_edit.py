# SPDX-License-Identifier: Apache-2.0

"""Applying an edited risk acceptance."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.services.ctem.cases import acceptance_leave
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.risks import accepted_risk_edit as ctem_accepted_risk_edit
from app.services.ctem.risks import accepted_risks as ledger

if TYPE_CHECKING:
    from app.services.ctem.scoping.pending_events import PendingEvents


async def apply(
    db: AsyncSession,
    row: CtemAcceptedRisk,
    change: ctem_accepted_risk_edit.Change,
    *,
    actor: str,
    actor_kind: str,
    accepted: ledger.Acceptance,
    why: str,
    now: datetime,
    events: PendingEvents | None = None,
    trace: Mapping[str, str] | None = None,
) -> None:
    """Make *change* on *row*, and on its case while it is accepted. *accepted* says whose words a new reason is.

    What an entry could not confirm stays to be confirmed when no person is behind the change (``accepted.by``).
    *trace* goes on the history line (:func:`ledger.amend`).
    """
    case = await ctem_accepted_risk_edit.live_case(db, row)
    if change.end:
        # Before its case, which would end it with a reason of its own.
        ledger.end(db, row, actor=actor, at=now, reason=why, trace=trace)
        if case is not None:
            await db.flush()
            await store.update_case(
                db, case, actor=actor, actor_kind=actor_kind, state="new", reason=why, now=now, events=events
            )
        return
    if change.items is not None:
        covers = [ledger.stored_item(item) for item in change.items]
        confirmed: dict[str, Any] = {"to_confirm": []} if accepted.by else {}
        ledger.amend(db, row, actor=actor, at=now, why=why, trace=trace, covers=covers, **confirmed)
        await acceptance_leave.leave_open_cases(db, row, now=now, events=events)
    owner = change.owner or (row.owner_user_id, row.owner_group_id, row.owner_name)
    reason = change.reason.strip()[:2000] if change.reason is not None else row.reason
    until = change.expires_at if change.dated else row.expires_at
    source = accepted.reason_source if change.reason is not None else row.reason_source
    if case is not None:
        case.accepted_until, case.accepted_reason = until, reason
        if change.owner is not None:
            rules.check_owner(case.state, owner[0] or owner[1])
            case.owner_user_id, case.owner_group_id = owner[0], owner[1]
        store.note_accepted_change(db, case, actor=actor, reason=why, now=now)
    ledger.amend(
        db,
        row,
        actor=actor,
        at=now,
        why=why,
        trace=trace,
        reason=reason,
        reason_source=source,
        expires_at=until,
        owner_user_id=owner[0],
        owner_group_id=owner[1],
        owner_name=owner[2],
    )
