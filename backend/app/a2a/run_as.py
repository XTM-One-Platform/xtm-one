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

"""The user an exposed company-managed agent acts as, chosen by an administrator (#7507).

An exposure starts as its agent's stored owner (``exposure.resolve_run_as``):
for a built-in agent, the account the platform was seeded with, which often
has no user in OpenCTI or OpenAEV. An administrator may choose another user on
the live exposure. What the choice does, and does not do:

* **the next run acts as the chosen user**, and so does every agent it calls. A
  run already created keeps the identity it was created with to its end, a
  resume after a worker restart included (``AssignmentRun.user_id``). A task
  waiting for its caller's answer continues with a new run: that one acts as
  the chosen user, with the caller's own message and the question it was asked;
* the card URL and the partner's credentials do not change;
* ``partner_owner_reads`` goes off: it lends the runs and fleets of one person,
  and is asked again for the next one;
* the quota and the cost stay where they were, on the exposed agent's owner
  (:func:`payer_context`);
* a new exposure starts as the agent's owner again. The choice is not carried
  over, and the reset is said: in the exposure notice and on the agent's
  Tooling tab (:func:`reset_from`).

A personal agent always acts as its owner. No agent tool makes this choice.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import safe_uuid
from app.models.a2a import A2AExposure
from app.models.agent import Agent
from app.services.run_origin import NOBODY, RunOrigin

#: The run's ``trigger_context`` key naming who pays a partner run whose
#: exposure acts as a chosen user. Absent: the acting identity, as before.
PAYER_KEY = "a2a_payer"

#: Read by the administrator in the dialog: it names no request field.
INACTIVE_REFUSAL = "This user is deactivated or no longer exists. Choose another user."


def carried_modules(agent: Any) -> list[str]:
    """The modules (OpenCTI, OpenAEV, OpenCRQ) *agent* is bound to, in a stable order."""
    from app.services.fleet_run_as import MODULE_PROVIDERS

    bound = {str(p) for p in (getattr(agent, "integration_template_bindings", None) or [])}
    bound |= {str(p) for p in (getattr(agent, "integration_bindings", None) or {})}
    return [p for p in MODULE_PROVIDERS if p in bound]


def subject_modules(agent: Any) -> set[str]:
    """The modules every seeded automation of *agent* requires (#7339): what the agent is about."""
    from app.agents.builtin_agents import FLEET_REQUIRED_MODULES

    slug = getattr(agent, "slug", None)
    required = [set(modules) for (owner, _name), modules in FLEET_REQUIRED_MODULES.items() if owner == slug]
    return set.intersection(*required) if required else set()


@dataclass(frozen=True)
class ModuleCheck:
    """What a user brings to an agent's modules."""

    #: Connected on the platform, but not for this user.
    not_connected: tuple[str, ...]
    #: The ones that refuse the choice; empty: the user can be chosen.
    blocking: tuple[str, ...]


async def check_modules(db: AsyncSession, agent: Any, user_id: uuid.UUID) -> ModuleCheck:
    """The fleet automations' connection check (``fleet_run_as``), for an exposed agent.

    A module is required when the agent is about it. Any other one is
    optional: the agent works without it, so the user needs one of the modules
    the agent carries, not all. A module nobody connected on the platform is
    absent, and never asked for.
    """
    from app.services.fleet_run_as import missing_providers
    from app.services.integration_state import connected_modules

    connected = await connected_modules(db)
    carried = [p for p in carried_modules(agent) if p in connected]
    missing = await missing_providers(db, user_id, carried)
    subject = subject_modules(agent)
    blocking = [p for p in missing if p in subject]
    if not blocking and carried and len(missing) == len(carried):
        blocking = missing
    return ModuleCheck(not_connected=tuple(missing), blocking=tuple(blocking))


async def choose_run_as(
    db: AsyncSession, *, agent: Agent, exposure: A2AExposure, actor: Any, user_id: Any
) -> tuple[uuid.UUID, uuid.UUID] | None:
    """Make *exposure* act as *user_id*; ``(before, after)``, ``None`` when nothing changed.

    Refused with ``module_run_as.RunAsRefusedError``: the checks of a fleet
    automation's run-as, administrator only. The caller audits and commits.
    """
    from app.a2a.notifications import ACTIVITY_RUN_AS_CHANGED
    from app.models.activity import Activity
    from app.services.fleet_run_as import missing_refusal
    from app.services.module_run_as import RunAsRefusedError, resolve

    if not getattr(actor, "is_admin", False):
        raise RunAsRefusedError(403, "Only an administrator can choose who an exposed agent acts as.")
    if not agent.is_company_managed:
        raise RunAsRefusedError(409, "A personal agent always acts as its owner.")
    if agent.enabled is False:
        raise RunAsRefusedError(409, "This agent is off: switch it on before choosing who it acts as.")
    try:
        chosen = await resolve(db, actor=actor, raw=user_id, providers=[])
    except RunAsRefusedError as exc:
        if exc.status == 422:
            raise RunAsRefusedError(422, INACTIVE_REFUSAL) from None
        raise
    check = await check_modules(db, agent, chosen)
    if check.blocking:
        raise RunAsRefusedError(400, missing_refusal(list(check.blocking)))

    before = exposure.run_as_user_id
    if before == chosen and exposure.run_as_chosen_at is not None:
        return None
    exposure.run_as_user_id = chosen
    exposure.run_as_chosen_at = datetime.now(UTC)
    exposure.run_as_chosen_by_user_id = actor.id
    if before != chosen:
        # It lends the runs and fleets of the identity it was switched on for.
        exposure.partner_owner_reads = False
        for recipient, title, summary in (
            (
                chosen,
                f"External work on '{agent.name}' now acts as you",
                "An administrator chose your account for the tasks external A2A partners send to this agent. "
                "It sees what you see, your personal and group-shared data included.",
            ),
            (
                before,
                f"External work on '{agent.name}' no longer acts as you",
                "An administrator chose another account for the tasks external A2A partners send to this agent. "
                "A task already running finishes as you.",
            ),
        ):
            db.add(
                Activity(
                    user_id=recipient,
                    activity_type=ACTIVITY_RUN_AS_CHANGED,
                    agent_id=agent.id,
                    agent_name=agent.name,
                    title=title,
                    summary=summary,
                )
            )
    return before, chosen


def lost_choice(exposures: Iterable[A2AExposure], run_as: uuid.UUID) -> A2AExposure | None:
    """The revoked exposure whose chosen identity an exposure acting as *run_as* did not take over.

    *exposures* are the agent's; the last chosen one counts. ``None`` when no
    identity was ever chosen, or when it is the one in force.
    """
    chosen = [e for e in exposures if e.revoked_at is not None and e.run_as_chosen_at is not None]
    last = max(chosen, key=lambda e: e.revoked_at or datetime.min.replace(tzinfo=UTC), default=None)
    return last if last is not None and last.run_as_user_id != run_as else None


async def reset_from(db: AsyncSession, exposure: A2AExposure) -> uuid.UUID | None:
    """The user an administrator had chosen before *exposure* replaced theirs, until they choose again."""
    if exposure.run_as_chosen_at is not None:
        return None
    rows = await db.execute(
        select(A2AExposure).where(
            A2AExposure.agent_id == exposure.agent_id,
            A2AExposure.revoked_at.is_not(None),
            A2AExposure.run_as_chosen_at.is_not(None),
        )
    )
    lost = lost_choice(rows.scalars().all(), exposure.run_as_user_id)
    return lost.run_as_user_id if lost is not None else None


async def payer_context(db: AsyncSession, exposure: A2AExposure) -> dict[str, str]:
    """What a partner run records of who pays it: the exposed agent's owner, whoever it acts as.

    Empty while nobody chose an identity: the run acts as that owner already.
    """
    if getattr(exposure, "run_as_chosen_at", None) is None:
        return {}
    owner = (await db.execute(select(Agent.user_id).where(Agent.id == exposure.agent_id))).scalar_one_or_none()
    return {PAYER_KEY: str(owner)} if owner is not None else {}


def recorded_payer(trigger_context: Any) -> uuid.UUID | None:
    """The payer a partner run recorded (:func:`payer_context`), ``None`` when it recorded none."""
    if not isinstance(trigger_context, Mapping) or trigger_context.get("source") != "a2a":
        return None
    return safe_uuid(trigger_context.get(PAYER_KEY))


async def partner_origin(db: AsyncSession, agent: Any, trigger_context: Any) -> RunOrigin:
    """The quota origin of a partner run on *agent*: nobody started it, a recorded payer pays it.

    ``quota_payer`` still decides (an agent's own owner, the person an
    administrator charges it to); the recorded payer only stands where the
    acting identity would have been charged.
    """
    from app.services.quota import quota_payer
    from app.services.run_origin import with_origin

    owner = recorded_payer(trigger_context)
    if owner is None:
        return NOBODY
    with with_origin(NOBODY):
        return RunOrigin(str(await quota_payer(db, agent, owner)))
