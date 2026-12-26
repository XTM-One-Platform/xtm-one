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

"""Who is accountable for an agent: the one rule its quota and its cost share (#6650).

The owner of an agent carries its quota (``quota.quota_payer``) and its whole
cost (``tracing/attribution.py``, ``tracing/attribution_backfill.py``), whoever
uses the agent and however it is started, company-managed agents included.

A built-in agent has no accountable owner: its row belongs to the seed
administrator account and cannot be transferred, so charging that account would
let its quota block everybody. Nor has an agent whose row names no owner. Both
keep the rule of the person who uses them.

Past usage counts for the owner AT THE TIME of the usage. The changes of owner
are read from the ``transfer_ownership`` audit entries of the agent (kept past
the audit retention, ``audit_retention.py``) and from the snapshots of account
deactivations, which hand agents to a successor. An agent with no change on
record always belonged to its owner of today. An agent deleted since is known
by its tombstone; when that names the platform administrator account it may
have been a built-in agent, so nobody is accountable.
"""

from __future__ import annotations

import uuid
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import Agent
from app.models.agent_tombstone import AgentTombstone
from app.models.audit_log import AuditLog
from app.models.fleet import FLEET_ROLE_MEMBER, FleetMember
from app.models.user import User, is_platform_admin
from app.models.user_deactivation import UserDeactivation

#: The audit action of an owner transfer (``api/v1/helpers.apply_owner_transfer``).
TRANSFER_ACTION = "transfer_ownership"


def accountable_owner(agent: Any) -> uuid.UUID | None:
    """The owner who carries the quota and the cost of *agent*; None for a built-in agent or one with no owner."""
    if agent is None or getattr(agent, "is_builtin", False):
        return None
    return getattr(agent, "user_id", None)


@dataclass(frozen=True)
class OwnerChange:
    at: datetime
    previous: uuid.UUID | None
    new: uuid.UUID | None
    #: A reactivation gives back only what nobody touched meanwhile: kept when the later owners agree.
    presumed: bool = False


def settle_changes(current: uuid.UUID | None, changes: Iterable[OwnerChange]) -> list[OwnerChange]:
    """*changes* in order, without the presumed ones the owner that followed contradicts."""
    settled: list[OwnerChange] = []
    follows = current
    for change in sorted(changes, key=lambda item: item.at, reverse=True):
        if change.presumed and change.new != follows:
            continue
        settled.append(change)
        follows = change.previous
    settled.reverse()
    return settled


def owner_at(current: uuid.UUID | None, changes: Sequence[OwnerChange], at: datetime) -> uuid.UUID | None:
    """The owner at *at*: whom the first later change took the agent from, else the *current* one."""
    for change in changes:
        if change.at > at:
            return change.previous
    return current


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _owner_changes(
    db: AsyncSession, agent_ids: Sequence[uuid.UUID] | None, since: datetime
) -> dict[uuid.UUID, list[OwnerChange]]:
    """The changes of owner of *agent_ids* (None: of every agent) after *since*, unsettled."""
    changes: dict[uuid.UUID, list[OwnerChange]] = {}
    query = select(AuditLog.entity_id, AuditLog.created_at, AuditLog.details).where(
        AuditLog.entity_type == "agent",
        AuditLog.action == TRANSFER_ACTION,
        AuditLog.entity_id.is_not(None),
        AuditLog.created_at > since,
    )
    if agent_ids is not None:
        query = query.where(AuditLog.entity_id.in_(agent_ids))
    for row in (await db.execute(query)).all():
        details = row.details or {}
        changes.setdefault(row.entity_id, []).append(
            OwnerChange(_aware(row.created_at), _uuid(details.get("old_owner_id")), _uuid(details.get("new_owner_id")))
        )
    episodes = await db.execute(
        select(
            UserDeactivation.user_id,
            UserDeactivation.successor_user_id,
            UserDeactivation.deactivated_at,
            UserDeactivation.reactivated_at,
            UserDeactivation.snapshot,
        ).where(or_(UserDeactivation.deactivated_at > since, UserDeactivation.reactivated_at > since))
    )
    wanted = None if agent_ids is None else set(agent_ids)
    for row in episodes.all():
        for entry in (row.snapshot or {}).get("transfers") or []:
            agent_id = _uuid(entry.get("id"))
            if entry.get("table") != "agents" or agent_id is None or (wanted is not None and agent_id not in wanted):
                continue
            of_agent = changes.setdefault(agent_id, [])
            of_agent.append(OwnerChange(_aware(row.deactivated_at), row.user_id, row.successor_user_id))
            if row.reactivated_at is not None:
                of_agent.append(
                    OwnerChange(_aware(row.reactivated_at), row.successor_user_id, row.user_id, presumed=True)
                )
    return changes


async def _deleted_agent_owners(db: AsyncSession, agent_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID | None]:
    """The owner of each deleted agent at its deletion; None when the platform administrator's (maybe a built-in)."""
    rows = await db.execute(
        select(AgentTombstone.agent_id, AgentTombstone.user_id, User)
        .outerjoin(User, User.id == AgentTombstone.user_id)
        .where(AgentTombstone.agent_id.in_(agent_ids))
    )
    return {
        agent_id: None if user is not None and is_platform_admin(user) else owner_id
        for agent_id, owner_id, user in rows.all()
    }


async def fleets_with_cost_department(db: AsyncSession, fleet_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """The fleets a cost department is applied to: those with a home member nobody is accountable for."""
    rows = await db.execute(
        select(FleetMember.fleet_id)
        .join(Agent, Agent.id == FleetMember.agent_id)
        .where(
            FleetMember.fleet_id.in_(fleet_ids),
            FleetMember.role == FLEET_ROLE_MEMBER,
            or_(Agent.is_builtin.is_(True), Agent.user_id.is_(None)),
        )
    )
    return set(rows.scalars())


async def _owners_of_today(db: AsyncSession, agent_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID | None]:
    """The accountable owner of each agent now, a deleted one's at its deletion."""
    rows = await db.execute(select(Agent.id, Agent.user_id, Agent.is_builtin).where(Agent.id.in_(agent_ids)))
    owners = {row.id: accountable_owner(row) for row in rows.all()}
    deleted = [agent_id for agent_id in agent_ids if agent_id not in owners]
    if deleted:
        owners.update(await _deleted_agent_owners(db, deleted))
    return owners


async def accountable_owners[K: Hashable](
    db: AsyncSession, usage: Mapping[K, tuple[uuid.UUID, datetime | None]]
) -> dict[K, uuid.UUID | None]:
    """``key -> accountable owner`` of each ``(agent, when it was used)`` of *usage*.

    ``None`` as the time is now: the owner of today, with no history read.
    """
    agent_ids = sorted({agent_id for agent_id, _at in usage.values()}, key=str)
    if not agent_ids:
        return {}
    owners = await _owners_of_today(db, agent_ids)
    past = [_aware(at) for _agent_id, at in usage.values() if at is not None]
    changes: dict[uuid.UUID, list[OwnerChange]] = {}
    owned = [agent_id for agent_id in agent_ids if owners.get(agent_id) is not None]
    if past and owned:
        found = await _owner_changes(db, owned, min(past))
        changes = {agent_id: settle_changes(owners[agent_id], of_agent) for agent_id, of_agent in found.items()}
    return {
        key: owners.get(agent_id)
        if at is None
        else owner_at(owners.get(agent_id), changes.get(agent_id, []), _aware(at))
        for key, (agent_id, at) in usage.items()
    }


@dataclass(frozen=True)
class OwnerIndex:
    """The accountable owner of an agent on a day, as SQL: what an analytics read groups and filters by.

    A day belongs to the owner the agent had as the day began, like a rollup
    row (``attribution_backfill``): a transfer during the day leaves that day
    with the former owner.
    """

    #: ``(last day, former owner, agents)`` of each change of owner, the oldest first.
    former: tuple[tuple[date, uuid.UUID | None, frozenset[uuid.UUID]], ...] = ()
    #: The platform administrator's accounts: a deleted agent of theirs may have been a built-in one.
    administrators: frozenset[uuid.UUID] = frozenset()

    def owner(self, agent_id: Any, day: Any) -> Any:
        """The owner of the agent in the column *agent_id* on the *day* column; NULL when nobody is accountable."""
        live = (
            select(Agent.user_id)
            .where(Agent.id == agent_id, Agent.is_builtin.is_not(True))
            .correlate_except(Agent)
            .scalar_subquery()
        )
        deleted = select(AgentTombstone.user_id).where(AgentTombstone.agent_id == agent_id)
        if self.administrators:
            deleted = deleted.where(AgentTombstone.user_id.not_in(sorted(self.administrators, key=str)))
        today = func.coalesce(live, deleted.correlate_except(AgentTombstone).scalar_subquery())
        if not self.former:
            return today
        return case(
            *(
                (and_(agent_id.in_(sorted(agents, key=str)), day <= last_day), literal(owner, UUID(as_uuid=True)))
                for last_day, owner, agents in self.former
            ),
            else_=today,
        )


async def load_owner_index(db: AsyncSession, since: datetime) -> OwnerIndex:
    """The :class:`OwnerIndex` of the days from *since* on."""
    found = await _owner_changes(db, None, since)
    owners = await _owners_of_today(db, sorted(found, key=str)) if found else {}
    former: dict[tuple[datetime, uuid.UUID | None], set[uuid.UUID]] = {}
    for agent_id, changes in found.items():
        if owners.get(agent_id) is None:
            continue
        for change in settle_changes(owners[agent_id], changes):
            former.setdefault((change.at, change.previous), set()).add(agent_id)
    administrators = await db.execute(select(User.id).where(User.email == settings.admin_email))
    return OwnerIndex(
        former=tuple(
            # A change at midnight sharp is the new owner's day already.
            ((at.astimezone(UTC) - timedelta(microseconds=1)).date(), previous, frozenset(agents))
            for (at, previous), agents in sorted(former.items(), key=lambda item: (item[0][0], str(item[0][1])))
        ),
        administrators=frozenset(administrators.scalars()),
    )
