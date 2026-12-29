# SPDX-License-Identifier: Apache-2.0

"""The events and transitions of a case."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events


def transition(
    case: CtemCase,
    target: str,
    at: datetime,
    *,
    reason: str | None = None,
    evidence: str | None = None,
    actor: str = SYSTEM_ACTOR,
) -> CtemCaseEvent:
    row = case_events.case_event(
        case.id, actor, "state", at, from_value=case.state, to_value=target, reason=reason, evidence=evidence
    )
    case.state = target
    case.state_since = at
    if target not in ("accepted_risk",):
        case.accepted_reason = None
        case.accepted_until = None
    return row


async def events_of(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CtemCaseEvent]]:
    """The history of several cases, oldest first (the loop measures, CTEM-30 #937)."""
    out: dict[uuid.UUID, list[CtemCaseEvent]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    rows = await db.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id.in_(case_ids)).order_by(CtemCaseEvent.at.asc())
    )
    for row in rows.scalars():
        out.setdefault(row.case_id, []).append(row)
    return out
