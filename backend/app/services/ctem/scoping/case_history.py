# SPDX-License-Identifier: Apache-2.0

"""The events and transitions of a case."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services.ctem.core import reopened_proof
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events

#: The closed states a pass reaches. An accepted risk that ends says nothing against a pass.
PROVEN_STATES = ("resolved", "mitigated_watching")


def overrule_passes(case: CtemCase, target: str, at: datetime, devices: Iterable[str] | None = None) -> None:
    """Mark the passes of *case* when it moves from a proven close back to an open *target* (#7343).

    *devices*: the names the reopening is about; none: the whole case. Called before the state is written.
    """
    if case.state in PROVEN_STATES and target in OPEN_STATES and getattr(case, "validations", None):
        case.validations = reopened_proof.overrule(case.validations, reopened_proof.mark(at, devices))


def transition(
    case: CtemCase,
    target: str,
    at: datetime,
    *,
    reason: str | None = None,
    evidence: str | None = None,
    actor: str = SYSTEM_ACTOR,
    devices: Iterable[str] | None = None,
    keeps_proof: bool = False,
) -> CtemCaseEvent:
    """Move *case* to *target*; the event the caller adds.

    A reopening overrules the passes of the case (:func:`overrule_passes`): for *devices* alone when given, and not at
    all with *keeps_proof*, when it only undoes a close no check made.
    """
    if not keeps_proof:
        overrule_passes(case, target, at, devices)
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
