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

"""Give a fleet to another user: its owner or an administrator.

``POST /api/v1/fleets/{id}/transfer`` calls :func:`transfer_fleet`. The rules:

* **Who.** :func:`app.api.v1.helpers.apply_owner_transfer` with the owner
  allowed: an administrator, or the owner of a personal fleet. A ``config``
  grantee manages the fleet but does not own it; a company-managed fleet stays
  with administrators. A built-in or the Platform Health fleet is refused: the
  seed owns it, a person duplicates it and transfers the copy.
* **Slug.** A fleet slug is unique per owner, so the fleet takes a free slug
  among the new owner's fleets (``unique_fleet_slug``), as on the admin path.
* **Members.** With ``include_agents`` (the default), every home member agent
  the former owner owns moves with the fleet through
  :func:`app.api.v1.agents.transfer_agent_owner`, the one agent transfer: its
  assignments follow, the former owner's grant is kept on request; the
  handovers of and to the moved agents are judged again once all have moved. A member someone else owns, a company-managed or a
  built-in one stays where it is and is named in ``agents_kept``.
* **Former owner.** ``keep_access`` leaves a ``config`` grant on the fleet and
  on every agent that moved.
* **Workspace.** The fleet's workspace is never moved (it may hold other
  fleets and the former owner's conversations). When the new owner cannot
  open it, a warning says so; nothing is shared behind anyone's back.
* **Impact.** The answer names what the transfer stops: integrations no longer
  lent, handovers deactivated, automations cut, what stays filed under the
  former owner. ``fleet_transfer_check.check_fleet_transfer`` answers the same
  before the transfer, without making it.

The caller commits.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.helpers import (
    apply_owner_transfer,
    get_user_group_ids,
    keep_former_owner_access,
    may_transfer_owner,
    user_visible_filter,
)
from app.core.utils import safe_uuid
from app.models.agent import Agent
from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
from app.models.user import User
from app.models.workspace import Workspace
from app.services.fleet_transfer_check import FleetTransferImpact, active_handovers, orphaned_of, transfer_impact
from app.services.fleets import refresh_handovers_of_agents, unique_fleet_slug
from app.services.health.read_only import HEALTH_READ_ONLY_REFUSAL, is_health_fleet


@dataclass
class FleetTransferResult:
    """What a fleet transfer moved and what it left."""

    transferred: bool
    agents_transferred: list[str] = field(default_factory=list)
    agents_kept: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: What the transfer stops, ``None`` when nothing moved.
    impact: FleetTransferImpact | None = None


async def transfer_fleet(
    db: AsyncSession,
    *,
    actor: User,
    fleet: Fleet,
    new_owner_id: str,
    keep_access: bool,
    include_agents: bool,
    request: Request | None = None,
) -> FleetTransferResult:
    """Give *fleet* (and the home members its owner owns) to *new_owner_id*."""
    from app.api.v1.agents import refuse_builtin_transfer, transfer_agent_owner

    if is_health_fleet(fleet):
        raise HTTPException(status_code=403, detail=HEALTH_READ_ONLY_REFUSAL)
    refuse_builtin_transfer(fleet, "fleet", copy_verb="Fork")

    former_owner_id = fleet.user_id
    target_id = safe_uuid(new_owner_id)
    if target_id is not None and target_id != former_owner_id and may_transfer_owner(actor, fleet, allow_owner=True):
        # Before the owner moves: the slug is unique among the new owner's fleets.
        fleet.slug = await unique_fleet_slug(db, target_id, fleet.slug)
    moved = await apply_owner_transfer(
        db,
        actor=actor,
        entity=fleet,
        new_owner_id=new_owner_id,
        entity_type="fleet",
        entity_name=fleet.name,
        request=request,
        allow_owner=True,
    )
    if not moved:
        return FleetTransferResult(transferred=False)
    await keep_former_owner_access(db, fleet, former_owner_id, keep=keep_access)
    result = FleetTransferResult(transferred=True)

    members = (
        (
            await db.execute(
                select(Agent)
                .join(FleetMember, FleetMember.agent_id == Agent.id)
                .where(FleetMember.fleet_id == fleet.id, FleetMember.role == FLEET_ROLE_MEMBER)
                .order_by(Agent.name, Agent.id)
                .with_for_update(of=Agent)
            )
        )
        .scalars()
        .all()
    )
    handovers_before = await active_handovers(db, [agent.id for agent in members])
    orphaned_before: dict[uuid.UUID, set[str]] = {}
    moved_agents: list[Agent] = []
    for agent in members:
        movable = (
            include_agents
            and agent.user_id == former_owner_id
            and not agent.is_company_managed
            and not agent.is_builtin
        )
        if not movable:
            result.agents_kept.append(agent.name)
            continue
        orphaned_before[agent.id] = await orphaned_of(db, agent)
        await transfer_agent_owner(
            db,
            actor=actor,
            agent=agent,
            new_owner_id=new_owner_id,
            keep_access=keep_access,
            request=request,
            deferred_refresh=moved_agents,
        )
        result.agents_transferred.append(agent.name)
    await refresh_handovers_of_agents(db, [agent.id for agent in moved_agents])

    new_owner = await db.get(User, fleet.user_id)
    workspace = await db.get(Workspace, fleet.workspace_id)
    unreadable: str | None = None
    if new_owner is not None and workspace is not None:
        group_ids = await get_user_group_ids(db, new_owner.id)
        reachable = (
            await db.execute(
                select(Workspace.id).where(
                    Workspace.id == workspace.id,
                    user_visible_filter(Workspace, new_owner.id, group_ids, is_admin=new_owner.is_admin),
                )
            )
        ).scalar_one_or_none()
        if reachable is None:
            unreadable = workspace.name
            result.warnings.append(
                f"{new_owner.full_name or new_owner.email} cannot open the workspace "
                f"'{workspace.name}' this fleet works in: share it with them, or bind "
                "the fleet to a workspace they can use."
            )
    if new_owner is not None:
        moved_ids = {agent.id for agent in moved_agents}
        result.impact = await transfer_impact(
            db,
            actor=actor,
            moved=moved_agents,
            former_owner_id=former_owner_id,
            new_owner=new_owner,
            workspace=unreadable,
            orphaned_before=orphaned_before,
            handovers_before={pair for pair in handovers_before if moved_ids & set(pair)},
        )
    return result
