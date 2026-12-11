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

"""A variant's changes checked against its agent, and resolved (dev-docs/evaluation-variants.md, D3).

:func:`resolve_changes` refuses what no run could measure:

- an agent whose turn takes the pipeline fast path (``skip_llm``, a decision
  agent): it returns before the turn reads any override;
- a target the agent does not bind (a Prompt it does not attach, a skill it
  does not bind) or a version that does not exist;
- a change that changes nothing: a ``set`` whose effective value is the
  agent's (a cap is compared after the turn's own resolution: the agent's, its
  home fleet's or the platform's, then the chat floor), a ``pin`` on the
  version the agent runs, a ``remove`` of what the agent does not have.

Each resolved change carries the name of the element it targets, so a run's
``variant_snapshot`` reads without the agent's current state.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.prompt import Prompt
from app.services.evaluation.variants.ops import Change, ChangeRefusedError


@dataclass(frozen=True)
class ResolvedChange:
    change: Change
    # The Prompt's or the skill's name; None for a target with no element.
    target_name: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {**self.change.as_dict(), "target_name": self.target_name}


def _bound(ids: list[object] | None) -> set[str]:
    return {str(item) for item in ids or []}


async def _effective_max_iterations(db: AsyncSession, agent: Agent, value: int | None) -> int:
    from app.models.general_assistant_config import chat_loop_max_iterations
    from app.services.evaluation.overrides import EvaluationOverrides, agent_turn_max_iterations

    overrides = EvaluationOverrides({"max_iterations": value}) if value is not None else EvaluationOverrides()
    return chat_loop_max_iterations(await agent_turn_max_iterations(db, agent, overrides))


def _same_text(value: object, current: str | None) -> bool:
    return isinstance(value, str) and value.strip() == (current or "").strip()


async def _resolve_prompt(db: AsyncSession, agent: Agent, change: Change, element_id: uuid.UUID) -> ResolvedChange:
    from app.services.prompt_versioning import get_active_prompt_version_number, get_prompt_version

    if str(element_id) not in _bound(agent.prompt_ids):
        raise ChangeRefusedError(f"Prompt {element_id} is not attached to the agent")
    name = await db.scalar(select(Prompt.name).where(Prompt.id == element_id))
    if name is None:
        raise ChangeRefusedError(f"Prompt {element_id} no longer exists")
    if change.op == "pin":
        version = int(change.value)  # type: ignore[call-overload]
        if await get_prompt_version(db, prompt_id=element_id, version_number=version) is None:
            raise ChangeRefusedError(f"Prompt '{name}' has no version {version}")
        if await get_active_prompt_version_number(db, prompt_id=element_id) == version:
            raise ChangeRefusedError(f"Version {version} is the one the agent runs for Prompt '{name}'")
    return ResolvedChange(change, name)


async def _resolve_skill(db: AsyncSession, agent: Agent, change: Change, element_id: uuid.UUID) -> ResolvedChange:
    from app.services.skill_versioning import get_active_skill_version_number, get_skill_version

    if str(element_id) not in _bound(agent.skill_ids):
        raise ChangeRefusedError(f"Skill {element_id} is not bound to the agent")
    row = (await db.execute(select(AgentSkill.name, AgentSkill.content).where(AgentSkill.id == element_id))).first()
    if row is None:
        raise ChangeRefusedError(f"Skill {element_id} no longer exists")
    if change.op == "set" and _same_text(change.value, row.content):
        raise ChangeRefusedError(f"The text is the content of skill '{row.name}'")
    if change.op == "pin":
        version = int(change.value)  # type: ignore[call-overload]
        if await get_skill_version(db, element_id, version) is None:
            raise ChangeRefusedError(f"Skill '{row.name}' has no version {version}")
        if await get_active_skill_version_number(db, element_id) == version:
            raise ChangeRefusedError(f"Version {version} is the one the agent runs for skill '{row.name}'")
    return ResolvedChange(change, row.name)


async def _resolve_persona(db: AsyncSession, agent: Agent, change: Change) -> ResolvedChange:
    from app.services.prompt_versioning import get_active_agent_persona_version_number, get_agent_persona_version

    if change.op == "set" and _same_text(change.value, agent.persona):
        raise ChangeRefusedError("The text is the agent's persona")
    if change.op == "remove" and not (agent.persona or "").strip():
        raise ChangeRefusedError("The agent has no persona to remove")
    if change.op == "pin":
        version = int(change.value)  # type: ignore[call-overload]
        if await get_agent_persona_version(db, agent_id=agent.id, version_number=version) is None:
            raise ChangeRefusedError(f"The persona has no version {version}")
        if await get_active_agent_persona_version_number(db, agent_id=agent.id) == version:
            raise ChangeRefusedError(f"Version {version} is the persona the agent runs")
    return ResolvedChange(change)


async def _resolve(db: AsyncSession, agent: Agent, change: Change) -> ResolvedChange:
    kind, element_id = change.target.kind, change.target.element_id
    if kind == "prompt" and element_id is not None:
        return await _resolve_prompt(db, agent, change, element_id)
    if kind == "skill" and element_id is not None:
        return await _resolve_skill(db, agent, change, element_id)
    if kind == "persona":
        return await _resolve_persona(db, agent, change)
    if kind == "guardrails" and _same_text(change.value, agent.guardrails):
        raise ChangeRefusedError("The text is the agent's guardrails")
    if kind == "prompts" and not agent.prompt_ids:
        raise ChangeRefusedError("The agent attaches no Prompt to remove")
    if kind == "skills" and not agent.skill_ids:
        raise ChangeRefusedError("The agent binds no skill to remove")
    if kind == "temperature" and agent.temperature is not None and float(agent.temperature) == change.value:
        raise ChangeRefusedError(f"The agent already runs at temperature {change.value:g}")
    if kind == "reasoning_effort" and agent.reasoning_effort == change.value:
        raise ChangeRefusedError(f"The agent already runs with reasoning effort {change.value}")
    if kind == "max_iterations":
        variant_cap = await _effective_max_iterations(db, agent, int(change.value))  # type: ignore[call-overload]
        if variant_cap == await _effective_max_iterations(db, agent, None):
            raise ChangeRefusedError(
                f"The agent already runs with {variant_cap} iterations at most: the chat floor, "
                "its own, its fleet's or the platform's cap gives the same"
            )
    return ResolvedChange(change)


async def resolve_changes(db: AsyncSession, agent: Agent, changes: list[Change]) -> list[ResolvedChange]:
    """*changes* resolved against *agent*, or :class:`ChangeRefusedError` naming the first refused one."""
    from app.services.decision_agent import is_decision_agent

    if agent.skip_llm or is_decision_agent(agent):
        raise ChangeRefusedError(
            "The agent's turn runs its pipeline without the model, so no variant would change what it answers"
        )
    return [await _resolve(db, agent, change) for change in changes]
