# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""One-off boot handoffs of a fleet's decisions to its recommendations (#2871).

An administrator who approved, outside the platform, every waiting decision
of a fleet and its move to full autonomy, and whose only lever is a restart,
is served by a :class:`BootHandoff` listed in :data:`HANDOFFS`. On boot,
for each handoff whose fleet exists on THIS database and whose marker audit
row is absent:

1. the fleet moves to ``autonomous`` with every gate of its catalog pinned
   ``run`` (an ``autonomy_level_change`` audit row, so the seed keeps it);
2. every open decision of the fleet is answered with its own recommended
   option through the path a click takes (``decision_router.answer_decision``:
   a paused run, a tool approval, a work item), as the approving
   administrator, so the waiting runs resume and act exactly as on a click.
   A tool approval is approved; a decision without a recommendation stays
   open and is logged;
3. a marker audit row is written, so the handoff never runs again.

A handoff whose fleet is not on the database is a no-op: no other instance
or tenant is touched and no default changes. A session advisory lock keeps
two replicas from running it together.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import false, or_, select, text

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The audit action of the marker that makes a handoff run once.
MARKER_ACTION = "fleet_boot_handoff"
#: The surface an answer is recorded under (one of ``decision_router.SURFACES``).
ANSWER_SURFACE = "router"
#: The pin and level a handoff applies.
HANDOFF_LEVEL = "autonomous"
_LOCK_KEY = "fleet-boot-handoff"


@dataclass(frozen=True)
class BootHandoff:
    """One fleet whose decisions an administrator approved outside the platform."""

    key: str
    fleet_id: uuid.UUID
    approver_email: str
    approved_on: str

    @property
    def note(self) -> str:
        return (
            f"Approved by the administrator {self.approver_email} via the CEO Office on {self.approved_on} "
            "(boot handoff: recommended option applied)"
        )


#: The handoffs this build carries. Each acts only on the database holding its fleet.
HANDOFFS: tuple[BootHandoff, ...] = (
    BootHandoff(
        key="ctem-loop-2026-11-28",
        fleet_id=uuid.UUID("e39a3b24-2927-4196-97d6-9fb0a48a3677"),
        approver_email="samuel.hassine@filigran.io",
        approved_on="28 Nov 2026",
    ),
)


def recommended_option(ask: Any, *, approval: bool = False) -> str | None:
    """The option a person agreeing with the ask clicks: its recommendation; ``approve`` for a tool approval."""
    if approval:
        return "approve"
    if not isinstance(ask, dict):
        return None
    recommendation = str(ask.get("recommendation") or "").strip()
    if not recommendation:
        return None
    for option in ask.get("options") or []:
        if isinstance(option, dict):
            key = str(option.get("key") or "").strip()
            if key and key.casefold() == recommendation.casefold():
                return key
    return None


def run_pins(gates: Any) -> dict[str, str]:
    """``{gate key: "run"}`` for every gate of *gates* that has a key."""
    from app.services.fleet_autonomy import PIN_RUN

    return {str(g.get("key")): PIN_RUN for g in gates or [] if isinstance(g, dict) and g.get("key")}


async def _done(db: Any, handoff: BootHandoff) -> bool:
    from app.models.audit_log import AuditLog

    row = (
        await db.execute(
            select(AuditLog.id)
            .where(
                AuditLog.action == MARKER_ACTION,
                AuditLog.entity_type == "fleet",
                AuditLog.entity_id == handoff.fleet_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def _raise_autonomy(db: Any, fleet: Any, approver: Any, handoff: BootHandoff) -> None:
    from app.services.audit import log_system_audit
    from app.services.fleet_autonomy import clean_pins, effective_gates, effective_level

    previous = effective_level(fleet.autonomy_level)
    gates = effective_gates(fleet.approval_gates, fleet.documentation, None, fleet.approval_pins, fleet.customer_gates)
    pins = {**clean_pins(fleet.approval_pins), **run_pins(gates)}
    fleet.autonomy_level = HANDOFF_LEVEL
    fleet.approval_pins = pins
    await db.flush()
    # The action the PATCH writes: the seed reads it as a person's choice and keeps the level.
    await log_system_audit(
        db,
        actor=f"boot-handoff:{handoff.key}",
        anchor_user_id=approver.id,
        action="autonomy_level_change",
        entity_type="fleet",
        entity_id=fleet.id,
        entity_name=fleet.name,
        summary=f"Autonomy level of fleet '{fleet.name}' set to {HANDOFF_LEVEL}: {handoff.note}",
        details={"from": previous, "to": HANDOFF_LEVEL, "pins_run": sorted(pins), "reason": handoff.note},
    )
    await db.commit()


def home_member_agents_query(fleet_id: uuid.UUID) -> Any:
    """The agents *fleet_id* owns: its home members, never its ``connected`` rows.

    A connected agent belongs to another fleet (or to none); its decisions are not
    this fleet's to answer.
    """
    from app.models.fleet import FLEET_ROLE_MEMBER, FleetMember

    return select(FleetMember.agent_id).where(
        FleetMember.fleet_id == fleet_id,
        FleetMember.role == FLEET_ROLE_MEMBER,
        FleetMember.agent_id.is_not(None),
    )


async def _member_agent_ids(db: Any, fleet_id: uuid.UUID) -> list[uuid.UUID]:
    rows = (await db.execute(home_member_agents_query(fleet_id))).scalars()
    return [r for r in rows if r is not None]


async def _open_decisions(db: Any, fleet: Any) -> list[tuple[str, Any, bool]]:
    """``(decision id, ask, is a tool approval)`` of every open decision of *fleet*."""
    from app.models.assignment import AssignmentRun
    from app.models.decision import Decision, public_id
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    agents = await _member_agent_ids(db, fleet.id)
    items = (
        await db.execute(
            select(WorkItem.id, WorkItem.ask).where(
                WorkItem.needs_human.is_(True),
                WorkItem.status.not_in(list(WORK_ITEM_TERMINAL_STATUSES)),
                or_(
                    WorkItem.workspace_id == fleet.workspace_id,
                    WorkItem.owner_agent_id.in_(agents) if agents else false(),
                ),
            )
        )
    ).all()
    out: list[tuple[str, Any, bool]] = [(public_id("work_item", wid), ask, False) for wid, ask in items]
    if agents:
        runs = (
            await db.execute(
                select(AssignmentRun.id, AssignmentRun.pending_approvals, Decision.ask)
                .outerjoin(
                    Decision,
                    (Decision.source_type == "run")
                    & (Decision.source_id == AssignmentRun.id)
                    & (Decision.status == "open"),
                )
                .where(AssignmentRun.status == "awaiting_human", AssignmentRun.agent_id.in_(agents))
            )
        ).all()
        out.extend((public_id("run", rid), ask, bool(pending)) for rid, pending, ask in runs)
    return out


async def _answer_all(fleet_id: uuid.UUID, approver_id: uuid.UUID, handoff: BootHandoff) -> tuple[int, int, int]:
    """Answer every open decision of the fleet with its recommendation; ``(answered, skipped, failed)``."""
    from app.core.database import async_session
    from app.models.fleet import Fleet
    from app.models.user import User
    from app.services.decision_router import answer_decision

    async with async_session() as db:
        fleet = await db.get(Fleet, fleet_id)
        decisions = await _open_decisions(db, fleet) if fleet is not None else []
    answered = skipped = failed = 0
    for decision_id, ask, approval in decisions:
        option = recommended_option(ask, approval=approval)
        if option is None:
            skipped += 1
            logger.warning("Boot handoff %s: %s has no recommended option, left open", handoff.key, decision_id)
            continue
        try:
            async with async_session() as db:
                approver = await db.get(User, approver_id)
                await answer_decision(
                    db,
                    decision_id,
                    approver,
                    option=option,
                    text=None if approval else handoff.note,
                    surface=ANSWER_SURFACE,
                    acting_as=f"system:boot-handoff:{handoff.key}",
                )
                await db.commit()
            answered += 1
        except Exception as exc:
            failed += 1
            logger.warning(
                "Boot handoff %s: %s not answered: %s", handoff.key, decision_id, format_exception_message(exc)
            )
    return answered, skipped, failed


async def apply_handoff(handoff: BootHandoff) -> bool:
    """Apply *handoff* once on the database holding its fleet; whether it ran."""
    from app.core.database import async_session
    from app.models.fleet import Fleet
    from app.models.user import User
    from app.services.audit import log_system_audit

    async with async_session() as db:
        fleet = await db.get(Fleet, handoff.fleet_id)
        if fleet is None or await _done(db, handoff):
            return False
        approver = (
            await db.execute(select(User).where(User.email == handoff.approver_email, User.role == "admin"))
        ).scalar_one_or_none()
        if approver is None:
            logger.warning(
                "Boot handoff %s: approver %s is not an administrator here", handoff.key, handoff.approver_email
            )
            return False
        approver_id = approver.id
        await _raise_autonomy(db, fleet, approver, handoff)
    answered, skipped, failed = await _answer_all(handoff.fleet_id, approver_id, handoff)
    async with async_session() as db:
        fleet = await db.get(Fleet, handoff.fleet_id)
        await log_system_audit(
            db,
            actor=f"boot-handoff:{handoff.key}",
            anchor_user_id=approver_id,
            action=MARKER_ACTION,
            entity_type="fleet",
            entity_id=handoff.fleet_id,
            entity_name=getattr(fleet, "name", None),
            summary=f"Boot handoff {handoff.key}: {answered} decision(s) answered with their recommendation",
            details={"handoff": handoff.key, "answered": answered, "skipped": skipped, "failed": failed},
        )
        await db.commit()
    logger.info(
        "Boot handoff %s: fleet %s autonomous, %d answered, %d without recommendation, %d failed",
        handoff.key,
        handoff.fleet_id,
        answered,
        skipped,
        failed,
    )
    return True


async def run_boot_handoffs() -> int:
    """Apply every pending handoff of :data:`HANDOFFS` under one advisory lock; how many ran. Never raises."""
    from app.core.database import async_session

    ran = 0
    try:
        async with async_session() as lock_db:
            taken = await lock_db.scalar(text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _LOCK_KEY})
            if not taken:
                return 0
            try:
                for handoff in HANDOFFS:
                    try:
                        if await apply_handoff(handoff):
                            ran += 1
                    except Exception as exc:
                        logger.error("Boot handoff %s failed: %s", handoff.key, format_exception_message(exc))
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _LOCK_KEY})
    except Exception as exc:
        logger.error("Boot handoffs not run: %s", format_exception_message(exc))
    return ran
