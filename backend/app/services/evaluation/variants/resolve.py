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

"""A variant's changes checked against its agent (dev-docs/evaluation-variants.md, D3).

:func:`check_against_agent` refuses what no run could measure:

- an agent whose turn takes the pipeline fast path (``skip_llm``, a decision
  agent): it returns before the turn reads any override;
- a target the agent does not bind (a Prompt it does not attach, a skill it
  does not bind) or a version that does not exist;
- a change that changes nothing: a ``set`` whose effective value is the
  agent's (a cap is compared after the turn's own resolution: the agent's, its
  home fleet's or the platform's, then the chat floor), a ``pin`` on the
  version the agent runs, a ``remove`` of what the agent does not have;
- a ``remove`` of what is not the model's choice: a built-in group the turn
  adds back from the groups the variant keeps, an integration, a custom tool
  or a built-in group (by its name, a sub-suite or a function) a step of the
  agent's pipeline names (it runs before and after the model).

The changes of one variant are checked together: removing two groups, one of
which would add the other back, is one change of the turn.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.custom_tool import CustomTool
from app.models.knowledge_base import KnowledgeBase
from app.models.mcp_server import MCPServer
from app.models.prompt import Prompt
from app.services.evaluation.overrides import REMOVED_ELEMENT_KEYS
from app.services.evaluation.variants.ops import KIND_LABELS, Change, ChangeRefusedError, Target

# The row a target of each instance-bound kind names.
ELEMENT_MODELS: dict[str, type[Prompt | AgentSkill | CustomTool | MCPServer | KnowledgeBase | Agent]] = {
    "prompt": Prompt,
    "skill": AgentSkill,
    "custom_tool": CustomTool,
    "mcp_server": MCPServer,
    "knowledge_base": KnowledgeBase,
    "handover": Agent,
}


def _bound(ids: list[object] | None) -> set[str]:
    return {str(item) for item in ids or []}


def bound_elements(agent: Agent, kind: str) -> set[str]:
    """What *agent* binds of a removable *kind*, as the target names it.

    An integration provider is bound directly or as a template each user's own
    integration fills (``agent_integration_providers``).
    """
    if kind == "integration":
        from app.services.agent_accounts.pipeline import agent_integration_providers

        return agent_integration_providers(agent)
    columns = {
        "builtin_tool": agent.builtin_tool_ids,
        "custom_tool": agent.custom_tool_ids,
        "mcp_server": agent.mcp_server_ids,
        "knowledge_base": agent.knowledge_base_ids,
        "handover": agent.handover_agent_ids,
    }
    return _bound(columns[kind])


async def element_names(db: AsyncSession, targets: Iterable[Target]) -> dict[str, str]:
    """The current name of every row *targets* name, by target key; a deleted row has none."""
    ids: dict[str, set[uuid.UUID]] = {}
    for target in targets:
        if isinstance(target.element_id, uuid.UUID) and target.kind in ELEMENT_MODELS:
            ids.setdefault(target.kind, set()).add(target.element_id)
    names: dict[str, str] = {}
    for kind, element_ids in ids.items():
        model = ELEMENT_MODELS[kind]
        for row in await db.execute(select(model.id, model.name).where(model.id.in_(element_ids))):
            names[f"{kind}:{row.id}"] = row.name
    return names


async def _effective_max_iterations(db: AsyncSession, agent: Agent, value: int | None) -> int:
    from app.models.general_assistant_config import chat_loop_max_iterations
    from app.services.evaluation.overrides import EvaluationOverrides, agent_turn_max_iterations

    overrides = EvaluationOverrides({"max_iterations": value}) if value is not None else EvaluationOverrides()
    return chat_loop_max_iterations(await agent_turn_max_iterations(db, agent, overrides))


def _same_text(value: object, current: str | None) -> bool:
    return isinstance(value, str) and value.strip() == (current or "").strip()


async def _check_prompt(db: AsyncSession, agent: Agent, change: Change, element_id: uuid.UUID) -> None:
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


async def _check_skill(db: AsyncSession, agent: Agent, change: Change, element_id: uuid.UUID) -> None:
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


async def _check_persona(db: AsyncSession, agent: Agent, change: Change) -> None:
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


def _builtin_group_runs(group: str, tool_name: str) -> bool:
    """Whether built-in *group* carries *tool_name*: the group, one of its sub-suites or one of its functions."""
    from app.services.builtin_allowed_tools import builtin_group_functions
    from app.services.builtin_tool_wiring import sub_suite_group

    return tool_name == group or sub_suite_group(tool_name) == group or tool_name in builtin_group_functions(group)


def _pipeline_names(agent: Agent, kind: str, element: str) -> bool:
    """Whether a step of *agent*'s pipeline (``prepare_tool_ref``, ``finalize_tool_ref``) runs *element*."""
    for ref in (agent.prepare_tool_ref, agent.finalize_tool_ref):
        if not isinstance(ref, dict):
            continue
        source = ref.get("source")
        if kind == "integration" and source == "integration" and ref.get("provider") == element:
            return True
        if kind == "custom_tool" and source == "custom_tool" and str(ref.get("tool_id")) == element:
            return True
        if kind == "builtin_tool" and source == "builtin" and _builtin_group_runs(element, str(ref.get("tool_name"))):
            return True
    return False


async def _check_removal(db: AsyncSession, agent: Agent, target: Target, removed_groups: Collection[str]) -> None:
    """*removed_groups*: every built-in group the variant removes, *target*'s included."""
    from app.services.builtin_tool_wiring import turn_builtin_keys

    kind, element = target.kind, str(target.element_id)
    label = KIND_LABELS[kind]
    bound = bound_elements(agent, kind)
    if element not in bound:
        raise ChangeRefusedError(f"The agent does not bind {label} '{element}'")
    model = ELEMENT_MODELS.get(kind)
    if model is not None and await db.scalar(select(model.id).where(model.id == target.element_id)) is None:
        raise ChangeRefusedError(f"{label[0].upper()}{label[1:]} {element} no longer exists")
    if _pipeline_names(agent, kind, element):
        raise ChangeRefusedError(
            f"The agent's pipeline runs {label} '{element}' before or after the model: it is not the model's to use"
        )
    # The turn's own expansion of the groups the variant keeps (``run_agent_chat``): a group it carries along stays.
    if kind == "builtin_tool":
        others = [group for group in agent.builtin_tool_ids or () if str(group) not in removed_groups]
        added = turn_builtin_keys(others, agent.builtin_allowed_tools, sandbox=bool(agent.is_sandbox))
        if element in added:
            raise ChangeRefusedError(f"The turn adds {label} '{element}' back whatever the agent binds")


def _removed_groups(changes: Iterable[Change]) -> frozenset[str]:
    return frozenset(
        str(change.target.element_id)
        for change in changes
        if change.op == "remove" and change.target.kind == "builtin_tool"
    )


async def _check(db: AsyncSession, agent: Agent, change: Change, removed_groups: Collection[str]) -> None:
    kind, element_id = change.target.kind, change.target.element_id
    if change.op == "remove" and kind in REMOVED_ELEMENT_KEYS:
        return await _check_removal(db, agent, change.target, removed_groups)
    if kind == "prompt" and isinstance(element_id, uuid.UUID):
        return await _check_prompt(db, agent, change, element_id)
    if kind == "skill" and isinstance(element_id, uuid.UUID):
        return await _check_skill(db, agent, change, element_id)
    if kind == "persona":
        return await _check_persona(db, agent, change)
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


async def check_removals(db: AsyncSession, agent: Agent, changes: Sequence[Change]) -> None:
    """:class:`ChangeRefusedError` naming the first removal of *changes* no run of *agent* would measure.

    At run start, on the agent as it is then: since the launch it may have
    gained a pipeline step running a removed element, or a group adding one back.
    """
    removed_groups = _removed_groups(changes)
    for change in changes:
        if change.op == "remove" and change.target.kind in REMOVED_ELEMENT_KEYS:
            await _check_removal(db, agent, change.target, removed_groups)


def _refuse_fast_path(agent: Agent) -> None:
    from app.services.decision_agent import is_decision_agent

    if agent.skip_llm or is_decision_agent(agent):
        raise ChangeRefusedError(
            "The agent's turn runs its pipeline without the model, so no variant would change what it answers"
        )


async def check_against_agent(db: AsyncSession, agent: Agent, changes: list[Change]) -> None:
    """:class:`ChangeRefusedError` naming the first of *changes* no run of *agent* would measure."""
    _refuse_fast_path(agent)
    removed_groups = _removed_groups(changes)
    for change in changes:
        await _check(db, agent, change, removed_groups)


async def applicable_changes(
    db: AsyncSession, agent: Agent, changes: Sequence[Change]
) -> tuple[list[Change], list[tuple[Change, str]]]:
    """*changes* split into those that apply to *agent* and those refused, each with its reason.

    For a variant whose changes may be dropped one by one (a package import):
    each is checked beside the others kept, again until none is dropped, since
    a dropped removal may make another one unmeasurable.
    """
    try:
        _refuse_fast_path(agent)
    except ChangeRefusedError as error:
        return [], [(change, str(error)) for change in changes]
    kept, dropped = list(changes), []
    while True:
        removed_groups = _removed_groups(kept)
        refused: list[tuple[Change, str]] = []
        for change in kept:
            try:
                await _check(db, agent, change, removed_groups)
            except ChangeRefusedError as error:
                refused.append((change, str(error)))
        if not refused:
            return kept, dropped
        dropped.extend(refused)
        kept = [change for change in kept if all(change is not other for other, _ in refused)]
