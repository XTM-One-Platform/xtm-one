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

"""Decision delegations: an administrator lets a named agent answer decisions (#2878).

The rules (``dev-docs/human-gates.md`` section 10):

- only an administrator grants or revokes, and only on their own behalf; each
  grant and revoke writes an audit row (``decision_delegation_grant`` /
  ``decision_delegation_revoke``);
- a delegation covers the decisions of one fleet (its workspace's work items,
  and the work items and paused runs of its home members, the scope of the boot
  handoff of #2871) or of one workspace (its work items, and the paused runs of
  the home members of the fleets it hosts);
- the delegated agent answers through ``decision_router.answer_decision`` as
  the delegating administrator, so each engine's recipient rule still applies,
  under the surface ``delegate``; the answer text and the work item's answer
  stamp read "agent X on behalf of Y", and an audit row
  ``decision_delegate_answer`` names both;
- a delegation never touches a fleet's autonomy level or its pins, and a
  revoked delegation, a delegating user who is no longer an active
  administrator, or a decision outside the scope answers nothing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.models.decision_delegation import (DELEGATION_SCOPES,
                                            DecisionDelegation)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: The surface an answer given by a delegated agent is recorded under.
DELEGATE_SURFACE = "delegate"
GRANT_ACTION = "decision_delegation_grant"
REVOKE_ACTION = "decision_delegation_revoke"
ANSWER_ACTION = "decision_delegate_answer"
#: Longest note kept on a grant.
MAX_NOTE_CHARS = 500


class DelegationError(ValueError):
    """A grant, a revoke or a delegated answer refused, with the reason a caller can show."""


@dataclass(frozen=True)
class DecisionScope:
    """What a decision belongs to: the workspace of its item, the agents that raised it."""

    workspace_id: uuid.UUID | None
    agent_id: uuid.UUID | None


def serialize(row: DecisionDelegation) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "scope_type": row.scope_type,
        "scope_id": str(row.scope_id),
        "delegate_agent_id": str(row.delegate_agent_id),
        "on_behalf_of_user_id": str(row.on_behalf_of_user_id),
        "note": row.note,
        "granted_at": row.granted_at.isoformat() if row.granted_at else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
        "active": row.revoked_at is None,
    }


def _as_uuid(value: Any, what: str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise DelegationError(f"{what} is not a valid id") from None


async def _scope_exists(db: AsyncSession, scope_type: str, scope_id: uuid.UUID) -> str | None:
    """The scope's name, or None when it does not exist."""
    if scope_type == "fleet":
        from app.models.fleet import Fleet

        fleet = await db.get(Fleet, scope_id)
        return fleet.name if fleet is not None else None
    from app.models.workspace import Workspace

    workspace = await db.get(Workspace, scope_id)
    return getattr(workspace, "name", None) or (str(scope_id) if workspace is not None else None)


async def grant(
    db: AsyncSession,
    admin: Any,
    *,
    scope_type: str,
    scope_id: Any,
    delegate_agent_id: Any,
    note: str = "",
) -> DecisionDelegation:
    """*admin* lets *delegate_agent_id* answer *scope*'s decisions on their behalf; audited."""
    from app.models.agent import Agent
    from app.services.audit import log_audit

    if not getattr(admin, "is_admin", False):
        raise DelegationError("only an administrator grants a decision delegation")
    if scope_type not in DELEGATION_SCOPES:
        raise DelegationError(f"scope_type must be one of {', '.join(DELEGATION_SCOPES)}")
    sid = _as_uuid(scope_id, "scope_id")
    aid = _as_uuid(delegate_agent_id, "delegate_agent_id")
    scope_name = await _scope_exists(db, scope_type, sid)
    if scope_name is None:
        raise DelegationError(f"no {scope_type} {sid}")
    agent = await db.get(Agent, aid)
    if agent is None:
        raise DelegationError(f"no agent {aid}")
    existing = (
        await db.execute(
            select(DecisionDelegation).where(
                DecisionDelegation.scope_type == scope_type,
                DecisionDelegation.scope_id == sid,
                DecisionDelegation.delegate_agent_id == aid,
                DecisionDelegation.on_behalf_of_user_id == admin.id,
                DecisionDelegation.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    row = DecisionDelegation(
        scope_type=scope_type,
        scope_id=sid,
        delegate_agent_id=aid,
        on_behalf_of_user_id=admin.id,
        note=(note or "").strip()[:MAX_NOTE_CHARS],
    )
    db.add(row)
    await db.flush()
    await log_audit(
        db,
        user=admin,
        action=GRANT_ACTION,
        entity_type="decision_delegation",
        entity_id=row.id,
        entity_name=f"{agent.name} on {scope_type} {scope_name}",
        summary=f"Let agent {agent.name} answer the decisions of {scope_type} {scope_name} on their behalf",
        details={"scope_type": scope_type, "scope_id": str(sid), "delegate_agent_id": str(aid), "note": row.note},
    )
    return row


async def revoke(db: AsyncSession, admin: Any, delegation_id: Any) -> DecisionDelegation:
    """End a delegation (kept for the audit); an administrator only, audited."""
    from app.services.audit import log_audit

    if not getattr(admin, "is_admin", False):
        raise DelegationError("only an administrator revokes a decision delegation")
    row = await db.get(DecisionDelegation, _as_uuid(delegation_id, "delegation id"))
    if row is None:
        raise DelegationError("no such delegation")
    if row.revoked_at is not None:
        return row
    row.revoked_at = datetime.now(UTC)
    row.revoked_by = admin.id
    await db.flush()
    await log_audit(
        db,
        user=admin,
        action=REVOKE_ACTION,
        entity_type="decision_delegation",
        entity_id=row.id,
        summary=f"Revoked the decision delegation of agent {row.delegate_agent_id} on {row.scope_type} {row.scope_id}",
        details={"scope_type": row.scope_type, "scope_id": str(row.scope_id)},
    )
    return row


async def list_delegations(
    db: AsyncSession, *, delegate_agent_id: Any = None, include_revoked: bool = False
) -> list[DecisionDelegation]:
    query = select(DecisionDelegation).order_by(DecisionDelegation.granted_at.desc())
    if delegate_agent_id is not None:
        query = query.where(DecisionDelegation.delegate_agent_id == _as_uuid(delegate_agent_id, "agent id"))
    if not include_revoked:
        query = query.where(DecisionDelegation.revoked_at.is_(None))
    return list((await db.execute(query)).scalars())


async def decision_scope(db: AsyncSession, raw_id: str) -> DecisionScope:
    """The workspace and the raising agent of the decision *raw_id* names (``work_item:`` and ``run:`` only)."""
    from app.services.decision_router import resolve

    ref, _row = await resolve(db, raw_id)
    if ref.source_type == "work_item":
        from app.models.work_item import WorkItem

        item = await db.get(WorkItem, ref.source_id)
        if item is None:
            raise DelegationError("decision not found")
        return DecisionScope(item.workspace_id, item.owner_agent_id)
    if ref.source_type == "run":
        from app.models.assignment import AssignmentRun

        run = await db.get(AssignmentRun, ref.source_id)
        if run is None:
            raise DelegationError("decision not found")
        return DecisionScope(None, run.agent_id)
    raise DelegationError("a delegated agent answers work items, paused runs and tool approvals only")


async def _home_fleets_of(db: AsyncSession, agent_id: uuid.UUID | None) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """``(fleet id, workspace id)`` of the home fleet of *agent_id* (at most one)."""
    if agent_id is None:
        return []
    from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember

    rows = await db.execute(
        select(Fleet.id, Fleet.workspace_id)
        .join(FleetMember, FleetMember.fleet_id == Fleet.id)
        .where(FleetMember.agent_id == agent_id, FleetMember.role == FLEET_ROLE_MEMBER)
    )
    return [(fid, wid) for fid, wid in rows.all()]


def covers(row: DecisionDelegation, scope: DecisionScope, home: list[tuple[uuid.UUID, uuid.UUID]]) -> bool:
    """Whether *row* covers a decision of *scope* whose raising agent's home fleet is *home* (pure)."""
    if row.revoked_at is not None:
        return False
    fleets = {fid for fid, _ in home}
    workspaces = {wid for _, wid in home}
    if row.scope_type == "fleet":
        # The fleet's own home members; a work item in the fleet's workspace is read by the caller.
        return row.scope_id in fleets
    return row.scope_id in workspaces or (scope.workspace_id is not None and row.scope_id == scope.workspace_id)


async def covering_delegation(db: AsyncSession, agent_id: Any, raw_id: str) -> DecisionDelegation | None:
    """The active delegation that lets *agent_id* answer *raw_id*, or None."""
    from app.models.fleet import Fleet

    aid = _as_uuid(agent_id, "agent id")
    rows = await list_delegations(db, delegate_agent_id=aid)
    if not rows:
        return None
    scope = await decision_scope(db, raw_id)
    home = await _home_fleets_of(db, scope.agent_id)
    for row in rows:
        if covers(row, scope, home):
            return row
        if row.scope_type == "fleet" and scope.workspace_id is not None:
            fleet = await db.get(Fleet, row.scope_id)
            if fleet is not None and fleet.workspace_id == scope.workspace_id:
                return row
    return None


async def answer_as_delegate(
    db: AsyncSession,
    *,
    agent_id: Any,
    raw_id: str,
    option: str | None,
    text: str | None = None,
) -> dict[str, Any]:
    """Answer *raw_id* with *option* as the administrator a delegation names; audited.

    Refused (:class:`DelegationError`) when no active delegation of *agent_id*
    covers the decision, or when its administrator is no longer an active one.
    The engine's own refusals (recipient rule, not waiting, unknown option)
    come back as ``fastapi.HTTPException`` from the router.
    """
    from app.models.agent import Agent
    from app.models.user import User
    from app.services.audit import log_system_audit
    from app.services.decision_router import answer_decision

    picked = (option or "").strip()
    if not picked:
        raise DelegationError("a delegated answer names one of the decision's options")
    row = await covering_delegation(db, agent_id, raw_id)
    if row is None:
        raise DelegationError(
            "no active decision delegation lets this agent answer this decision; an administrator grants one"
        )
    admin = await db.get(User, row.on_behalf_of_user_id)
    if admin is None or not getattr(admin, "is_active", True) or not getattr(admin, "is_admin", False):
        raise DelegationError("the administrator who granted this delegation is no longer an active administrator")
    agent = await db.get(Agent, row.delegate_agent_id)
    agent_name = getattr(agent, "name", None) or str(row.delegate_agent_id)
    admin_name = getattr(admin, "full_name", None) or admin.email
    stamp = f"answered by agent {agent_name} on behalf of {admin_name}"
    words = (text or "").strip()
    # A tool approval takes the rejection reason alone as its text; elsewhere the stamp travels with the answer.
    answer_text = f"{words} ({stamp})" if words else stamp
    result = await answer_decision(
        db,
        raw_id,
        admin,
        option=picked,
        text=answer_text if not _is_approval_option(picked) else (words or None),
        surface=DELEGATE_SURFACE,
        acting_as=f"agent {agent_name}",
    )
    await log_system_audit(
        db,
        actor=f"decision-delegate:{row.delegate_agent_id}",
        anchor_user_id=admin.id,
        action=ANSWER_ACTION,
        entity_type="decision",
        entity_name=raw_id,
        summary=f"Decision {raw_id} {stamp}: {picked}",
        details={
            "decision_id": raw_id,
            "option": picked,
            "delegation_id": str(row.id),
            "delegate_agent_id": str(row.delegate_agent_id),
            "on_behalf_of_user_id": str(admin.id),
        },
    )
    await db.commit()
    return {**result, "answered_by": stamp, "delegation_id": str(row.id)}


def _is_approval_option(option: str | None) -> bool:
    return (option or "").strip() in {"approve", "approve_always", "reject"}


__all__ = [
    "ANSWER_ACTION",
    "DELEGATE_SURFACE",
    "GRANT_ACTION",
    "REVOKE_ACTION",
    "DecisionScope",
    "DelegationError",
    "answer_as_delegate",
    "covering_delegation",
    "covers",
    "grant",
    "list_delegations",
    "revoke",
    "serialize",
]
