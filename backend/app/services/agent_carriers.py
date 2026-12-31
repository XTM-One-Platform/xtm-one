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

"""The carrier: whom an administrator charges the cost of an agent or a fleet to (#6669).

The cost (``tracing/attribution.py``, ``tracing/attribution_backfill.py``)
counts for the agent's carrier, else its home fleet's, else the accountable
owner (``agent_ownership.py``). A built-in agent has one once a carrier is set.
The quota follows only when the administrator chooses it (``carries_quota``, off
by default), and only for the runs nobody starts (:func:`unattended_payer`): the
person who starts a run always pays its quota (#7490, ``quota.quota_payer``).
Ownership, access, integrations and the identity a run acts as never change.

A carrier is dated (``CostCarrier``): usage counts for the one in force when it
happened, so setting one never moves past usage unless the administrator names
an earlier day. A carrier whose account is deactivated carries nothing while it
is: the agent falls back to its owner, and every read here says so
(``active: false``). The home fleet is the one the agent is in today.
"""

from __future__ import annotations

import uuid
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.department import CostCarrier
from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
from app.models.user import User
from app.models.user_deactivation import UserDeactivation
from app.services.agent_ownership import accountable_owner

ENTITY_AGENT = "agent"
ENTITY_FLEET = "fleet"
ENTITIES: tuple[str, ...] = (ENTITY_AGENT, ENTITY_FLEET)


class CarrierError(ValueError):
    """A carrier that cannot be set, in words an administrator reads."""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class _Person:
    """When an account could carry: its activity today and its past deactivations."""

    active: bool
    deactivated_at: datetime | None
    #: ``(deactivated, reactivated)`` of each closed episode.
    away: tuple[tuple[datetime, datetime], ...] = ()

    def carries_at(self, at: datetime) -> bool:
        if any(start <= at < end for start, end in self.away):
            return False
        return self.active or (self.deactivated_at is not None and at < self.deactivated_at)


async def _people(db: AsyncSession, user_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, _Person]:
    ids = sorted(set(user_ids), key=str)
    if not ids:
        return {}
    away: dict[uuid.UUID, list[tuple[datetime, datetime]]] = {}
    episodes = await db.execute(
        select(UserDeactivation.user_id, UserDeactivation.deactivated_at, UserDeactivation.reactivated_at).where(
            UserDeactivation.user_id.in_(ids), UserDeactivation.reactivated_at.is_not(None)
        )
    )
    for row in episodes.all():
        away.setdefault(row.user_id, []).append((_aware(row.deactivated_at), _aware(row.reactivated_at)))
    users = await db.execute(select(User.id, User.is_active, User.deactivated_at).where(User.id.in_(ids)))
    return {
        row.id: _Person(
            bool(row.is_active),
            _aware(row.deactivated_at) if row.deactivated_at else None,
            tuple(away.get(row.id, ())),
        )
        for row in users.all()
    }


def _in_force(rows: Sequence[Any], at: datetime) -> Any | None:
    """The row of one agent or fleet in force at *at* (*rows* oldest first); None when none names a person."""
    current = None
    for row in rows:
        if _aware(row.effective_from) > at:
            break
        current = row
    return current if current is not None and current.user_id is not None else None


@dataclass(frozen=True)
class Carrier:
    """Who carries an agent: its whole cost, and the quota of the runs nobody starts when *carries_quota*."""

    user_id: uuid.UUID
    carries_quota: bool


async def decided_carriers[K: Hashable](
    db: AsyncSession, usage: Mapping[K, tuple[uuid.UUID, datetime | None]]
) -> dict[K, Carrier]:
    """``key -> Carrier`` of each ``(agent, when it was used)`` of *usage*, a time of None being now.

    A key nobody carries is absent: its owner is accountable.
    """
    agent_ids = sorted({agent_id for agent_id, _at in usage.values()}, key=str)
    if not agent_ids:
        return {}
    home_fleets = select(FleetMember.fleet_id).where(
        FleetMember.agent_id.in_(agent_ids), FleetMember.role == FLEET_ROLE_MEMBER
    )
    rows = (
        await db.execute(
            select(
                CostCarrier.agent_id,
                CostCarrier.fleet_id,
                CostCarrier.user_id,
                CostCarrier.effective_from,
                CostCarrier.carries_quota,
            )
            .where(or_(CostCarrier.agent_id.in_(agent_ids), CostCarrier.fleet_id.in_(home_fleets)))
            .order_by(CostCarrier.effective_from, CostCarrier.created_at)
        )
    ).all()
    if not rows:
        return {}
    of_entity: dict[uuid.UUID, list[Any]] = {}
    for row in rows:
        of_entity.setdefault(row.agent_id or row.fleet_id, []).append(row)
    homes: dict[uuid.UUID, uuid.UUID] = {}
    if any(row.fleet_id is not None for row in rows):
        members = await db.execute(
            select(FleetMember.agent_id, FleetMember.fleet_id).where(
                FleetMember.agent_id.in_(agent_ids), FleetMember.role == FLEET_ROLE_MEMBER
            )
        )
        homes = {row.agent_id: row.fleet_id for row in members.all()}
    people = await _people(db, [row.user_id for row in rows if row.user_id is not None])
    now = datetime.now(UTC)
    answer: dict[K, Carrier] = {}
    for key, (agent_id, used_at) in usage.items():
        at = _aware(used_at) if used_at is not None else now
        decided = _in_force(of_entity.get(agent_id, ()), at)
        if decided is None and agent_id in homes:
            decided = _in_force(of_entity.get(homes[agent_id], ()), at)
        if decided is None:
            continue
        person = people.get(decided.user_id)
        if person is not None and person.carries_at(at):
            answer[key] = Carrier(decided.user_id, bool(decided.carries_quota))
    return answer


async def carriers[K: Hashable](
    db: AsyncSession, usage: Mapping[K, tuple[uuid.UUID, datetime | None]]
) -> dict[K, uuid.UUID]:
    """``key -> who carries its cost``, as :func:`decided_carriers`."""
    return {key: carrier.user_id for key, carrier in (await decided_carriers(db, usage)).items()}


async def unattended_payer(db: AsyncSession, agent: Any) -> uuid.UUID | None:
    """Whose quota a run of *agent* nobody starts counts on now.

    The carrier's when the administrator moved it, else the owner's; None for a
    built-in agent or one with no owner.
    """
    agent_id = getattr(agent, "id", None)
    if agent_id is not None:
        carrier = (await decided_carriers(db, {agent_id: (agent_id, None)})).get(agent_id)
        if carrier is not None and carrier.carries_quota:
            return carrier.user_id
    return accountable_owner(agent)


async def paid_agents(db: AsyncSession, user_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """``id -> name`` of the agents whose runs nobody starts count on the quota of *user_id*.

    The ones they carry with their quota, and the ones they own whose quota nobody else carries.
    """
    moved = select(CostCarrier).where(CostCarrier.user_id == user_id, CostCarrier.carries_quota)
    fleets = moved.with_only_columns(CostCarrier.fleet_id).where(CostCarrier.fleet_id.is_not(None))
    home = select(FleetMember.agent_id).where(FleetMember.role == FLEET_ROLE_MEMBER, FleetMember.fleet_id.in_(fleets))
    rows = (
        await db.execute(
            select(Agent.id, Agent.name, Agent.user_id, Agent.is_builtin).where(
                or_(
                    Agent.user_id == user_id,
                    Agent.id.in_(moved.with_only_columns(CostCarrier.agent_id)),
                    Agent.id.in_(home),
                )
            )
        )
    ).all()
    decided = await decided_carriers(db, {row.id: (row.id, None) for row in rows})
    paid = {}
    for row in rows:
        carrier = decided.get(row.id)
        payer = carrier.user_id if carrier is not None and carrier.carries_quota else accountable_owner(row)
        if payer == user_id:
            paid[row.id] = row.name
    return paid


async def find_person(db: AsyncSession, ref: str) -> uuid.UUID:
    """The account *ref* names, by id or by email (any case)."""
    text = ref.strip()
    try:
        clause = User.id == uuid.UUID(text)
    except ValueError:
        clause = func.lower(User.email) == text.lower()
    found = (await db.execute(select(User.id).where(clause).limit(2))).scalars().all()
    if len(found) != 1:
        raise CarrierError(f"No person {text!r}: give an account's id or email.")
    return found[0]


def _model(kind: str) -> Any:
    if kind not in ENTITIES:
        raise CarrierError(f"kind is one of {', '.join(ENTITIES)}.")
    return Agent if kind == ENTITY_AGENT else Fleet


def _column(kind: str) -> Any:
    return CostCarrier.agent_id if kind == ENTITY_AGENT else CostCarrier.fleet_id


async def set_carrier(
    db: AsyncSession,
    *,
    kind: str,
    entity_id: uuid.UUID,
    user_id: uuid.UUID | None,
    admin: User,
    since: date | None = None,
    carries_quota: bool = False,
    request: Any = None,
) -> dict[str, Any]:
    """Charge the agent or fleet to *user_id* (None: to nobody) from now, or from the day *since* on.

    The cost, and with *carries_quota* the quota of the runs nobody starts from
    now on: quota already spent never moves, whatever *since* is.

    In the caller's transaction, audited as *admin*'s: the caller checked they
    administer the platform. A decision replaces the later ones: from its
    first instant on, it is the one in force. With *since*, the stored usage of
    that day on is resolved again (``attribution_backfill.restart_walk``) and
    earlier usage does not change. Returns what :func:`describe_carriers` says.
    """
    from app.services.audit import log_audit

    entity = await db.get(_model(kind), entity_id)
    if entity is None:
        raise CarrierError(f"No {kind} {entity_id}.")
    now = datetime.now(UTC)
    if since is not None and since > now.date():
        raise CarrierError("since is a past day.")
    if carries_quota and user_id is None:
        raise CarrierError("The quota moves to a person: name one.")
    person = None
    if user_id is not None:
        person = await db.get(User, user_id)
        if person is None:
            raise CarrierError(f"No person {user_id}.")
        if not person.is_active:
            raise CarrierError(f"{person.email} is deactivated and cannot carry a cost.")
    start = datetime.combine(since, datetime.min.time(), tzinfo=UTC) if since is not None else now
    await db.execute(delete(CostCarrier).where(_column(kind) == entity_id, CostCarrier.effective_from >= start))
    db.add(
        CostCarrier(
            agent_id=entity_id if kind == ENTITY_AGENT else None,
            fleet_id=entity_id if kind == ENTITY_FLEET else None,
            user_id=user_id,
            effective_from=start,
            carries_quota=carries_quota,
            set_by=admin.id,
        )
    )
    await db.flush()
    if since is not None:
        from app.services.tracing.attribution_backfill import restart_walk

        await restart_walk(db, rewrite=True, since=since)
    whom = f"to {person.email}" if person is not None else "to nobody"
    quota = ", with the quota of the runs nobody starts" if carries_quota else ""
    await log_audit(
        db,
        user=admin,
        action="configure",
        entity_type=kind,
        entity_id=entity_id,
        entity_name=entity.name,
        summary=f"Charged the cost of {kind} '{entity.name}' {whom} from {start.isoformat()}{quota}",
        details={
            "carrier_user_id": str(user_id) if user_id else None,
            "effective_from": start.isoformat(),
            "carries_quota": carries_quota,
        },
        request=request,
    )
    [view] = await describe_carriers(db, kind=kind, entity_id=entity_id)
    return view


def _payer_view(
    carrier: Carrier | None, decided: Any, owner: uuid.UUID | None, users: Mapping[uuid.UUID, User]
) -> dict[str, Any] | None:
    """Who carries the cost of an agent now and through what; None for a built-in agent nobody carries."""
    payer = carrier.user_id if carrier is not None else owner
    if payer is None:
        return None
    user = users.get(payer)
    return {
        "via": "owner" if carrier is None else ENTITY_AGENT if decided is not None else ENTITY_FLEET,
        "user_id": str(payer),
        "email": user.email if user is not None else None,
        "full_name": user.full_name if user is not None else None,
        # Whether the runs nobody starts count on their quota too.
        "quota": carrier is None or carrier.carries_quota,
    }


def _charged_since(rows: Sequence[Any], decided: Any) -> datetime:
    """Since when the person of *decided* carries without a break: the quota option set later does not restart it."""
    start = _aware(decided.effective_from)
    for row in reversed(rows):
        if _aware(row.effective_from) > start:
            continue
        if row.user_id != decided.user_id:
            break
        start = _aware(row.effective_from)
    return start


async def describe_carriers(
    db: AsyncSession, *, kind: str | None = None, entity_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """The carrier of each agent and fleet that has one now, by name; the one asked for even without."""
    query = select(CostCarrier).order_by(CostCarrier.effective_from, CostCarrier.created_at)
    if kind is not None:
        _model(kind)
        query = query.where(_column(kind).is_not(None))
        if entity_id is not None:
            query = query.where(_column(kind) == entity_id)
    of_entity: dict[tuple[str, uuid.UUID], list[Any]] = {}
    for row in (await db.execute(query)).scalars():
        if row.agent_id is not None:
            of_entity.setdefault((ENTITY_AGENT, row.agent_id), []).append(row)
        elif row.fleet_id is not None:
            of_entity.setdefault((ENTITY_FLEET, row.fleet_id), []).append(row)
    now = datetime.now(UTC)
    current = {key: _in_force(rows, now) for key, rows in of_entity.items()}
    if kind is not None and entity_id is not None:
        current.setdefault((kind, entity_id), None)
    else:
        current = {key: row for key, row in current.items() if row is not None}
    names: dict[tuple[str, uuid.UUID], str] = {}
    owners: dict[uuid.UUID, uuid.UUID | None] = {}
    agent_ids = [key[1] for key in current if key[0] == ENTITY_AGENT]
    if agent_ids:
        agents = await db.execute(
            select(Agent.id, Agent.name, Agent.user_id, Agent.is_builtin).where(Agent.id.in_(agent_ids))
        )
        for agent in agents.all():
            names[ENTITY_AGENT, agent.id] = agent.name
            owners[agent.id] = accountable_owner(agent)
    fleet_ids = [key[1] for key in current if key[0] == ENTITY_FLEET]
    if fleet_ids:
        fleets = await db.execute(select(Fleet.id, Fleet.name).where(Fleet.id.in_(fleet_ids)))
        names.update({(ENTITY_FLEET, fleet.id): fleet.name for fleet in fleets.all()})
    effective = await decided_carriers(db, {agent_id: (agent_id, None) for agent_id in agent_ids})
    user_ids = {row.user_id for row in current.values() if row is not None}
    user_ids |= {carrier.user_id for carrier in effective.values()}
    user_ids |= {owner for owner in owners.values() if owner is not None}
    users = {user.id: user for user in (await db.execute(select(User).where(User.id.in_(user_ids)))).scalars()}
    answer = []
    # An agent or a fleet deleted since keeps its rows for its past usage, and is not listed.
    for key, name in sorted(names.items(), key=lambda item: (item[0][0], item[1].casefold(), str(item[0][1]))):
        decided = current[key]
        user = users.get(decided.user_id) if decided is not None else None
        view: dict[str, Any] = {
            "kind": key[0],
            "id": str(key[1]),
            "name": name,
            "carrier": None
            if decided is None
            else {
                "user_id": str(decided.user_id),
                "email": user.email if user is not None else None,
                "full_name": user.full_name if user is not None else None,
                "since": _charged_since(of_entity[key], decided).isoformat(),
                # False: deactivated or deleted, the owner carries it all meanwhile.
                "active": bool(user is not None and user.is_active),
                # Whether the runs nobody starts count on their quota too.
                "quota": decided.carries_quota,
            },
        }
        if key[0] == ENTITY_AGENT:
            carried_by = effective.get(key[1])
            view["carried_by_user_id"] = str(carried_by.user_id) if carried_by else None
            view["payer"] = _payer_view(carried_by, decided, owners.get(key[1]), users)
        answer.append(view)
    return answer
