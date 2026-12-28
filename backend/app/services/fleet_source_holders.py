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

"""Which fleet member holds which source (#4311).

A fleet routes a fact to the member that can read it. The Loop Orchestrator
holds no EDR or device-management binding (#2354), while a posture analyst
may hold Defender or Intune through its capability slots (#914): without
knowing that, the loop wrote such a fact "not readable" and gated a person.

:func:`source_holders` reads, from the members' own bindings at each run (a
bind or unbind shows at the next run, no seed), which one holds a source of
each capability (:data:`FACT_SOURCE_CAPABILITIES`, typed by the catalog, no
provider named here) and the member it is reached through.
:func:`fleet_source_holders_block` states them in the run prompt of a fleet
member that routes work (the orchestrator, or a member others report to),
only when one exists, so no other prompt grows.

A fleet where no member holds a Notification source (no email, chat or
messaging channel, the default install) gets one line saying so (#4482): a
decision option it words never promises that the fleet notifies anyone, so
an approver is never told a notice went out that no member could send.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.core.db_availability import recover_session
from app.services.fleet_capability_slots import CAPABILITIES, bound_ids, providers_for

logger = logging.getLogger(__name__)

#: The capabilities a fleet reads through the member holding them, the EDR / XDR
#: (onboarding, health, device ids) and the asset inventory's device-management
#: sources (managed or not, primary user, compliance) first, then every other
#: capability of the slots.
FACT_SOURCE_CAPABILITIES: tuple[str, ...] = (
    "edr_xdr",
    "asset_inventory",
    "device_management",
    *(c for c in CAPABILITIES if c not in ("edr_xdr", "asset_inventory", "device_management")),
)

FLEET_SOURCES_HEADER = "── Fleet sources (who reads what) ──"

#: The capability whose absence the block states (#4482).
NOTIFICATION_CAPABILITY = "notification"
NO_NOTIFICATION_LINE = (
    "- Notification: no member of this fleet holds a channel (email, chat or messaging), so a person is told "
    "in XTM One only. No option of a decision you word promises that the fleet notifies, warns or messages "
    "anyone: it says the notice is drafted for a person to send, and to whom."
)


@dataclass(frozen=True)
class MemberSources:
    """One home member as :func:`source_holders` reads it."""

    agent_id: str
    name: str
    role_label: str = ""
    bindings: Mapping[str, Any] | None = None
    template_bindings: Iterable[str] | None = None
    #: The name of the member it reports to; ``None`` reports to the orchestrator.
    parent_name: str | None = None


@dataclass(frozen=True)
class SourceHolder:
    capability: str
    label: str
    agent_id: str
    name: str
    role_label: str
    providers: tuple[str, ...]
    parent_name: str | None


def held_providers(
    bindings: Mapping[str, Any] | None, template_bindings: Iterable[str] | None, providers: frozenset[str]
) -> tuple[str, ...]:
    """The providers of *providers* a member holds: a bound id, or a per-user template binding."""
    held = {provider for provider, ids in bound_ids(bindings).items() if ids}
    held |= {str(p) for p in (template_bindings or ()) if p}
    return tuple(sorted(held & providers))


def source_holders(
    members: Iterable[MemberSources], catalog: Mapping[str, Any], *, exclude_agent_id: str | None = None
) -> list[SourceHolder]:
    """Per fact capability, the members holding one of its sources, in capability then member order."""
    rows = [m for m in members if m.agent_id != exclude_agent_id]
    out: list[SourceHolder] = []
    for capability in FACT_SOURCE_CAPABILITIES:
        providers = providers_for(capability, catalog)
        for member in rows:
            held = held_providers(member.bindings, member.template_bindings, providers)
            if held:
                out.append(
                    SourceHolder(
                        capability=capability,
                        label=CAPABILITIES[capability]["label"],
                        agent_id=member.agent_id,
                        name=member.name,
                        role_label=member.role_label,
                        providers=held,
                        parent_name=member.parent_name,
                    )
                )
    return out


def _provider_name(provider: str, catalog: Mapping[str, Any]) -> str:
    return str((catalog.get(provider) or {}).get("name") or provider)


def render_block(holders: list[SourceHolder], catalog: Mapping[str, Any], *, notification_held: bool = True) -> str:
    """The prompt block naming *holders*; ``""`` when there is none and the fleet can notify.

    *notification_held* is false when no member of the fleet, the reader
    included, holds a Notification source: the block then says so (#4482).
    """
    if not holders and notification_held:
        return ""
    lines = [f"\n\n{FLEET_SOURCES_HEADER}"]
    if holders:
        lines.append(
            "Sources held by the members of this fleet (read at this run). A fact on one of them (for an "
            "endpoint: onboarding, device ids, MAC, owner or primary user, managed or not) is read through "
            "that member before any gate or evidence request, and is never written as not readable:"
        )
    for h in holders:
        role = f" ({h.role_label})" if h.role_label else ""
        via = f", reached through {h.parent_name}" if h.parent_name else ""
        sources = ", ".join(_provider_name(p, catalog) for p in h.providers)
        lines.append(f"- {h.label}: {h.name}{role}{via}: {sources}")
    if not notification_held:
        lines.append(NO_NOTIFICATION_LINE)
    return "\n".join(lines)


def holds_notification(members: Iterable[MemberSources], catalog: Mapping[str, Any]) -> bool:
    """Whether any of *members* holds a source of the Notification capability (#4482)."""
    providers = providers_for(NOTIFICATION_CAPABILITY, catalog)
    return any(held_providers(m.bindings, m.template_bindings, providers) for m in members)


async def fleet_source_holders_block(db: Any, agent: Any, fleet_id: Any) -> str:
    """The :func:`render_block` of *agent*'s fleet when *agent* routes work in it; ``""`` otherwise.

    *agent* routes work when it is the fleet's orchestrator or a home member
    others report to. A failed read never fails the run: it gets no block.
    """
    if fleet_id is None or agent is None:
        return ""
    try:
        return await _block(db, agent, fleet_id)
    except Exception as exc:
        logger.exception("Fleet sources of fleet %s unreadable", fleet_id)
        await recover_session(db, exc)
        return ""


async def _block(db: Any, agent: Any, fleet_id: Any) -> str:
    from sqlalchemy import select

    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.models.agent import Agent
    from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember

    agent_id = str(getattr(agent, "id", ""))
    async with db.begin_nested():
        orchestrator_id = (
            await db.execute(select(Fleet.orchestrator_agent_id).where(Fleet.id == fleet_id))
        ).scalar_one_or_none()
        rows = list(
            (
                await db.execute(
                    select(FleetMember).where(
                        FleetMember.fleet_id == fleet_id,
                        FleetMember.role == FLEET_ROLE_MEMBER,
                        FleetMember.agent_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        agents = (
            {
                str(a.id): a
                for a in (await db.execute(select(Agent).where(Agent.id.in_([r.agent_id for r in rows]))))
                .scalars()
                .all()
            }
            if rows
            else {}
        )
    own_rows = {str(r.id) for r in rows if str(r.agent_id) == agent_id}
    routes = str(orchestrator_id) == agent_id or any(str(r.parent_member_id) in own_rows for r in rows)
    if not routes:
        return ""
    row_agent = {str(r.id): str(r.agent_id) for r in rows}

    def _name(aid: str | None) -> str | None:
        a = agents.get(aid or "")
        return getattr(a, "name", None) if a is not None else None

    members = [
        MemberSources(
            agent_id=str(r.agent_id),
            name=_name(str(r.agent_id)) or "",
            role_label=r.role_label or "",
            bindings=getattr(agents[str(r.agent_id)], "integration_bindings", None),
            template_bindings=getattr(agents[str(r.agent_id)], "integration_template_bindings", None),
            # Reached directly when it reports to this agent (or to the orchestrator).
            parent_name=(
                _name(row_agent.get(str(r.parent_member_id)))
                if r.parent_member_id and row_agent.get(str(r.parent_member_id)) != agent_id
                else None
            ),
        )
        for r in rows
        if str(r.agent_id) in agents
    ]
    return render_block(
        source_holders(members, PROVIDER_CATALOG, exclude_agent_id=agent_id),
        PROVIDER_CATALOG,
        notification_held=holds_notification(members, PROVIDER_CATALOG),
    )
