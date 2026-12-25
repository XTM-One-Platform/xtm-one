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

"""What stops working when a fleet changes owner.

:func:`check_fleet_transfer` runs the transfer itself inside a savepoint, reads
what the new owner's agents would lose, and rolls everything back: the check
and the transfer can never disagree. The transfer answers the same
:class:`FleetTransferImpact`. Nothing is shared or moved by either.

* **Integrations:** every binding of an agent that moves whose integration the
  new owner cannot see (``integration_credentials.orphaned_binding_ids``, the
  rule a run drops it by), each with the agents that bind it.
* **Handovers:** the active ones, of and to the agents that move, that the
  transfer deactivates.
* **Automations:** a platform event automation in scope ``all`` whose new owner
  is not an administrator, and an integration event automation on a provider the
  agent loses.
* **Work items and shared state:** what stays filed under the former owner,
  that the agents could no longer read when they run for the new owner.
* **Quota:** the new owner's agentic allowance beside the fleet's recent runs,
  for an administrator only.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Text, and_, cast, false, func, or_, select

from app.api.v1.helpers import get_user_group_ids, user_visible_filter
from app.core.utils import format_exception_message
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.integration import Integration
from app.models.shared_state import SHARED_STATE_ACTIVE_STATUS, SharedState
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services.fleets import granting_handover_ids
from app.services.integration_credentials import (
    canonical_integration_ids,
    flatten_binding_ids,
    orphaned_binding_ids,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.fleet import Fleet
    from app.models.user import User
    from app.services.fleet_transfer import FleetTransferResult

logger = logging.getLogger(__name__)

#: The runs shown beside the new owner's quota.
RECENT_RUNS_DAYS = 30

#: An active handover: the agent holding it, the agent it names.
Handover = tuple[uuid.UUID, uuid.UUID]


@dataclass
class LostIntegration:
    """An integration the agents that move can no longer use."""

    id: str
    name: str
    provider: str
    agents: list[str]


@dataclass
class LostHandover:
    """A handover the transfer deactivates; a name is ``None`` for an agent the actor cannot open."""

    from_agent: str | None
    to_agent: str | None


@dataclass
class CutAutomation:
    """An automation that stops hearing what starts it."""

    agent: str
    automation: str
    reason: str


@dataclass
class QuotaOutlook:
    """The new owner's agentic allowance for the current period; ``limit`` ``None``: no limit."""

    limit: int | None
    used: int
    period: str
    shared_pool: bool


@dataclass
class FleetTransferImpact:
    """What the transfer of a fleet stops, by kind; empty lists and zeros: nothing."""

    workspace: str | None = None
    integrations: list[LostIntegration] = field(default_factory=list)
    handovers: list[LostHandover] = field(default_factory=list)
    automations: list[CutAutomation] = field(default_factory=list)
    open_work_items: int = 0
    shared_states: int = 0
    recent_runs: int = 0
    quota: QuotaOutlook | None = None


async def active_handovers(db: AsyncSession, agent_ids: Iterable[uuid.UUID]) -> set[Handover]:
    """The handovers that grant today, held by or naming one of *agent_ids*."""
    ids = set(agent_ids)
    if not ids:
        return set()
    named = [cast(Agent.handover_agent_ids, Text).contains(str(i)) for i in ids]
    rows = await db.execute(
        select(Agent.id, Agent.handover_agent_ids, Agent.deprecated_handover_agent_ids).where(
            Agent.is_sandbox.isnot(True), or_(Agent.id.in_(ids), *named)
        )
    )
    return {
        (holder, target)
        for holder, configured, deprecated in rows.all()
        for target in map(uuid.UUID, granting_handover_ids(configured, deprecated))
        if target != holder and (holder in ids or target in ids)
    }


async def orphaned_of(db: AsyncSession, agent: Agent) -> set[str]:
    """The integrations *agent* binds that its owner cannot see."""
    bound = canonical_integration_ids(flatten_binding_ids(agent.integration_bindings))
    return await orphaned_binding_ids(db, agent.user_id, bound)


async def _lost_integrations(
    db: AsyncSession, moved: Sequence[Agent], before: dict[uuid.UUID, set[str]]
) -> tuple[list[LostIntegration], dict[uuid.UUID, set[str]]]:
    """The integrations lost, and per agent the providers it loses."""
    users: dict[str, list[Agent]] = {}
    for agent in moved:
        for integration_id in await orphaned_of(db, agent) - before.get(agent.id, set()):
            users.setdefault(integration_id, []).append(agent)
    if not users:
        return [], {}
    rows = await db.execute(
        select(Integration.id, Integration.name, Integration.provider)
        .where(Integration.id.in_([uuid.UUID(i) for i in users]))
        .order_by(func.lower(Integration.name), Integration.id)
    )
    lost: list[LostIntegration] = []
    providers: dict[uuid.UUID, set[str]] = {}
    for integration_id, name, provider in rows.all():
        agents = users[str(integration_id)]
        lost.append(LostIntegration(str(integration_id), name, provider, [a.name for a in agents]))
        for agent in agents:
            providers.setdefault(agent.id, set()).add(provider)
    return lost, providers


async def _lost_handovers(
    db: AsyncSession, actor: User, moved: Sequence[Agent], lost: set[Handover]
) -> list[LostHandover]:
    """*lost* by name: the agents that move, which the actor gives away, and any other they may open."""
    if not lost:
        return []
    group_ids = await get_user_group_ids(db, actor.id)
    rows = await db.execute(
        select(Agent.id, Agent.name).where(
            Agent.id.in_({agent for pair in lost for agent in pair}),
            user_visible_filter(Agent, actor.id, group_ids, is_admin=actor.is_admin),
        )
    )
    names: dict[uuid.UUID, str] = {agent_id: name for agent_id, name in rows.all()}
    names.update({agent.id: agent.name for agent in moved})
    named = [LostHandover(names.get(holder), names.get(target)) for holder, target in lost]
    return sorted(named, key=lambda h: ((h.from_agent or "~").lower(), (h.to_agent or "~").lower()))


async def _cut_automations(
    db: AsyncSession, moved: Sequence[Agent], new_owner: User, lost_providers: dict[uuid.UUID, set[str]]
) -> list[CutAutomation]:
    names = {agent.id: agent.name for agent in moved}
    rows = await db.execute(
        select(Assignment.agent_id, Assignment.name, Assignment.trigger_type, Assignment.trigger_config)
        .where(
            Assignment.agent_id.in_(names),
            Assignment.enabled.is_(True),
            Assignment.trigger_type.in_(("platform_event", "integration_event")),
        )
        .order_by(Assignment.name, Assignment.id)
    )
    cut: list[CutAutomation] = []
    for agent_id, name, trigger_type, raw in rows.all():
        config: dict[str, Any] = raw if isinstance(raw, dict) else {}
        if trigger_type == "platform_event":
            if config.get("scope") == "all" and not new_owner.is_admin:
                cut.append(CutAutomation(names[agent_id], name, "administrator_scope"))
        elif config.get("provider") in lost_providers.get(agent_id, set()):
            cut.append(CutAutomation(names[agent_id], name, "integration"))
    return cut


async def _left_behind(db: AsyncSession, agent_ids: list[uuid.UUID], former_owner_id: uuid.UUID) -> tuple[int, int]:
    """``(open work items, active shared state entries)`` filed under the former owner, in no workspace.

    An agent keeps reading an item the former owner filed on a hand-off grant
    (``work_item._handed_to_clause``); a shared state entry has no such grant.
    """
    from app.services.company_managed_writes import agent_writer
    from app.services.work_item import _handed_to_clause

    unread = [
        and_(
            WorkItem.owner_agent_id == agent_id,
            # An item no agent created compares to NULL: not handed.
            func.coalesce(_handed_to_clause(agent_writer(is_company_managed=False, agent_id=agent_id)), false()).is_(
                False
            ),
        )
        for agent_id in agent_ids
    ]
    items = await db.execute(
        select(func.count())
        .select_from(WorkItem)
        .where(
            WorkItem.user_id == former_owner_id,
            WorkItem.workspace_id.is_(None),
            WorkItem.is_company_managed.is_(False),
            or_(*unread),
            WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
        )
    )
    states = await db.execute(
        select(func.count())
        .select_from(SharedState)
        .where(
            SharedState.user_id == former_owner_id,
            SharedState.workspace_id.is_(None),
            SharedState.is_company_managed.is_(False),
            SharedState.owner_agent_id.in_(agent_ids),
            SharedState.status == SHARED_STATE_ACTIVE_STATUS,
        )
    )
    return int(items.scalar_one()), int(states.scalar_one())


async def _quota_outlook(db: AsyncSession, new_owner: User) -> QuotaOutlook | None:
    """The new owner's agentic allowance, ``None`` when it cannot be read."""
    from app.core.redis import redis_client
    from app.services.quota import get_user_quota_usage, resolve_full_quota_info

    try:
        resolved, _sources = await resolve_full_quota_info(db, await redis_client(), new_owner.id)
        usage = await get_user_quota_usage(db, new_owner.id)
    except Exception as exc:
        logger.warning("Fleet transfer: the quota of %s is unreadable: %s", new_owner.id, format_exception_message(exc))
        return None
    agentic = next((entry for entry in usage if entry["usage_type"] == "agentic"), None)
    if agentic is None:
        return None
    limit = (resolved.get("agentic") or {}).get("default")
    return QuotaOutlook(
        limit=int(limit) if limit is not None else None,
        used=int(agentic["count"]),
        period=str(agentic["period"]),
        shared_pool=agentic.get("scope") == "global",
    )


async def transfer_impact(
    db: AsyncSession,
    *,
    actor: User,
    moved: Sequence[Agent],
    former_owner_id: uuid.UUID | None,
    new_owner: User,
    workspace: str | None,
    orphaned_before: dict[uuid.UUID, set[str]],
    handovers_before: set[Handover],
) -> FleetTransferImpact:
    """What the transfer just made in this transaction stops, against what worked before it."""
    impact = FleetTransferImpact(workspace=workspace)
    ids = [agent.id for agent in moved]
    if ids:
        impact.integrations, lost_providers = await _lost_integrations(db, moved, orphaned_before)
        lost = handovers_before - await active_handovers(db, ids)
        impact.handovers = await _lost_handovers(db, actor, moved, lost)
        impact.automations = await _cut_automations(db, moved, new_owner, lost_providers)
        if former_owner_id is not None:
            impact.open_work_items, impact.shared_states = await _left_behind(db, ids, former_owner_id)
        since = datetime.now(UTC) - timedelta(days=RECENT_RUNS_DAYS)
        runs = select(func.count()).select_from(AssignmentRun)
        counted = await db.execute(runs.where(AssignmentRun.agent_id.in_(ids), AssignmentRun.created_at >= since))
        impact.recent_runs = int(counted.scalar_one())
    if actor.is_admin:
        impact.quota = await _quota_outlook(db, new_owner)
    return impact


async def check_fleet_transfer(
    db: AsyncSession, *, actor: User, fleet: Fleet, new_owner_id: str, keep_access: bool, include_agents: bool
) -> FleetTransferResult:
    """What the transfer would answer, without making it: ``transferred`` is ``False``, nothing is kept.

    Refused exactly when the transfer is.
    """
    from app.services.fleet_transfer import transfer_fleet

    savepoint = await db.begin_nested()
    try:
        result = await transfer_fleet(
            db,
            actor=actor,
            fleet=fleet,
            new_owner_id=new_owner_id,
            keep_access=keep_access,
            include_agents=include_agents,
        )
    finally:
        await savepoint.rollback()
    # The rollback expired the row: load it again for the caller to read.
    await db.refresh(fleet)
    result.transferred = False
    return result


def impact_lines(impact: FleetTransferImpact) -> list[str]:
    """*impact* as lines for an agent's answer; every integration is named."""
    unnamed = "an agent you cannot open"
    lines: list[str] = []
    if impact.workspace:
        lines.append(f"Workspace '{impact.workspace}': the new owner cannot open it; share it or bind another one.")
    for lost in impact.integrations:
        lines.append(f"Integration '{lost.name}' ({lost.provider}, id {lost.id}) lost by: {', '.join(lost.agents)}.")
    for handover in impact.handovers:
        lines.append(f"Handover deactivated: {handover.from_agent or unnamed} to {handover.to_agent or unnamed}.")
    for automation in impact.automations:
        why = "its integration is lost" if automation.reason == "integration" else "only an administrator hears it all"
        lines.append(f"Automation '{automation.automation}' of {automation.agent} stops hearing: {why}.")
    if impact.open_work_items:
        lines.append(f"Open work items left with the former owner, unread by the agents: {impact.open_work_items}.")
    if impact.shared_states:
        lines.append(f"Shared state entries left with the former owner, unread by the agents: {impact.shared_states}.")
    lines = lines or ["Nothing would stop working."]
    lines.append(f"Runs of these agents in the last {RECENT_RUNS_DAYS} days: {impact.recent_runs}.")
    if impact.quota is not None:
        limit = "no limit" if impact.quota.limit is None else str(impact.quota.limit)
        pool = ", shared by the whole platform" if impact.quota.shared_pool else ""
        lines.append(f"New owner's agentic quota: {impact.quota.used} used of {limit} for {impact.quota.period}{pool}.")
    return lines
