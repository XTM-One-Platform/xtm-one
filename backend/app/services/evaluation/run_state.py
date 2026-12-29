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

"""The state an evaluated agent runs with, read once when its run starts.

The version numbers a run pins (persona, prompts, tracked config fields,
skills) say which text was replayed, not everything the agent sends to the
model. The run state is that rest: the agent's settings, as stored or as the
turn resolves them (the budget merged with the home fleet's, the platform
defaults), and a digest of the content they point to (a skill's body, its
bundled files, the organization and fleet blocks of the prompt). It is folded into every ``full_loop`` and ``skip_llm``
fingerprint, so a change to any of it executes the next reuse-on run, and it is
stored on the run (``EvaluationRun.run_state``) as the record of what ran.

It is read as the evaluated turn reads it: the run's overrides (a replay's
pins, a variant's removals) applied, the platform defaults resolved. A digest
of the content as it is at run start cannot go stale through a writer that
skips a version.

Every ``Agent`` column is either read here, already in the fingerprint, left
to another part of the run state, or declared as not affecting the answer:
``tests/test_evaluation_run_state.py`` fails on a column in none of the lists.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.evaluation.overrides import (
    EMPTY_OVERRIDES,
    EvaluationOverrides,
    agent_turn_max_iterations,
    turn_reasoning_effort,
    without,
)

logger = logging.getLogger(__name__)

# ── What every Agent column is to the run state ──────────────────────────────

#: Read by :func:`load_agent_run_state`.
RUN_STATE_COLUMNS: frozenset[str] = frozenset(
    {
        "name",
        "description",
        "slug",
        "user_id",
        "is_company_managed",
        "is_builtin",
        "output_format",
        "prompt_ids",
        "skill_ids",
        "skill_load_modes",
        "knowledge_base_ids",
        "knowledge_base_permissions",
        "config",
        "budget_config",
        "reasoning_effort",
        "max_iterations",
        "organization_context_mode",
        "customer_notes",
        "approve_tool_calls",
    }
)

#: Already in the fingerprint through another input, named in the value.
FINGERPRINTED_COLUMNS: Mapping[str, str] = {
    "id": "agent_id",
    "persona": "persona_version",
    "guardrails": "agent_config_versions",
    "temperature": "agent_config_versions",
    "output_schema": "output_contract",
    "skip_llm": "execution_mode",
    "llm_model": "model_id",
    "llm_model_source": "model_id",
}

#: Read by the run state once the issue named in the value adds them.
PENDING_COLUMNS: Mapping[str, str] = {
    # The provider configuration serving the model.
    "llm_provider": "#3276",
    "llm_provider_id": "#3276",
    # Tools and pipeline tools.
    "builtin_tool_ids": "#3277",
    "builtin_allowed_tools": "#3277",
    "tool_deny_list": "#3277",
    "mcp_server_ids": "#3277",
    "mcp_allowed_tools": "#3277",
    "custom_tool_ids": "#3277",
    "integration_bindings": "#3277",
    "integration_template_bindings": "#3277",
    "integration_allowed_tools": "#3277",
    "integration_read_only": "#3277",
    "integration_template_read_only": "#3277",
    "integration_signatures": "#3277",
    "integration_element_bindings": "#3277",
    "integration_element_enforcement": "#3277",
    "integration_lending": "#3277",
    "integration_withholding": "#3277",
    "integration_live_writes": "#3277",
    "browser_profile_ids": "#3277",
    "browser_profile_read_only": "#3277",
    "runner_ids": "#3277",
    "runner_labels": "#3277",
    "channel_config": "#3277",
    "prepare_tool_ref": "#3277",
    "finalize_tool_ref": "#3277",
    "is_sandbox": "#3277",
    "health_role": "#3277",
    # The handover chain.
    "handover_agent_ids": "#3279",
    "handover_types": "#3279",
    "handover_conditions": "#3279",
    "handover_prompt": "#3279",
    "deprecated_handover_agent_ids": "#3279",
    "allow_self_fanout": "#3279",
    "wait_policy": "#3279",
    "work_item_owner_agent_ids": "#3279",
    "trace_supervision_target_agent_ids": "#3279",
    "coordination_access": "#3279",
}

#: Not read by an evaluated turn, or read without changing its answer.
NOT_AFFECTING_COLUMNS: Mapping[str, str] = {
    # Sharing: who may see or edit the agent.
    "shared_group_ids": "sharing",
    "shared_group_permissions": "sharing",
    "shared_user_ids": "sharing",
    "shared_user_permissions": "sharing",
    "access_restricted": "sharing",
    "hide_activity_from_non_admins": "sharing",
    "hide_runs": "sharing",
    # Catalog and seeding.
    "is_public_catalog": "catalog",
    "catalog_include_personal_tools": "catalog",
    "template_slug": "catalog (trace metadata only)",
    "customer_fields": "catalog (which seeded fields an organization changed)",
    # Display and classification.
    "icon": "display",
    "tags": "display",
    "supported_intents": "display",
    "supported_verticals": "display",
    "enabled": "whether the agent runs at all, not how it answers",
    # Memory: an evaluation turns every tier off.
    "memory_short_term_enabled": "memory",
    "memory_medium_term_enabled": "memory",
    "memory_persistent_enabled": "memory",
    "memory_user_enabled": "memory",
    # Other surfaces than an evaluated turn.
    "disable_chat": "chat surface",
    "available_channel_types": "channel surface",
    "web_enabled": "web widget",
    "web_token": "web widget",
    "web_suggested_prompts": "web widget",
    "web_uploads_enabled": "web widget",
    "web_mcp_server_ids": "web widget",
    "human_in_the_loop": "assignment runs",
    "human_in_the_loop_prompt": "assignment runs",
    "accept_caller_output_format": "a caller's format: an evaluation passes none",
    "health_enrolled": "Platform Health enrolment",
    "health_content_opt_in": "Platform Health enrolment",
    "cost_department_id": "cost attribution",
    "created_at": "bookkeeping",
    "updated_at": "bookkeeping",
}

#: The output format an agent answers in when none is set: not recorded.
DEFAULT_OUTPUT_FORMAT = "markdown"


def _digest(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _skills_state(
    db: AsyncSession, agent: Any, overrides: EvaluationOverrides, owner_id: str | None
) -> list[dict[str, Any]]:
    """Every attached skill that resolves, as the evaluated turn resolves it:
    visible to the agent's owner, enabled, a replay's pinned version in place
    of the live body. A disabled or unshared skill does not resolve, so it
    drops out of the state."""
    from app.models.agent_skill_resource import AgentSkillResource
    from app.services.builtin_tools.skills import build_skill_access_context, resolve_agent_skills

    removed = {str(sid) for sid in overrides.get("skill_ids_removed") or ()}
    skill_ids = [sid for sid in agent.skill_ids or () if str(sid) not in removed]
    if not skill_ids:
        return []
    pins = overrides.get("skill_versions")
    resolved = await resolve_agent_skills(
        db,
        skill_ids,
        access=await build_skill_access_context(db, agent.user_id, fallback_user_id=owner_id),
        always_load_ids=set(agent.always_load_skill_ids),
        version_pins=pins if isinstance(pins, dict) else None,
        # A placebo arm's stand-ins, recorded as the text the run sends.
        substitutes=overrides.get("skill_substitutes") or None,  # type: ignore[arg-type]
    )
    if not resolved:
        return []
    resources: dict[str, list[list[str]]] = {}
    rows = await db.execute(
        select(AgentSkillResource.skill_id, AgentSkillResource.path, AgentSkillResource.sha256)
        .where(AgentSkillResource.skill_id.in_([skill.id for skill in resolved]))
        .order_by(AgentSkillResource.path)
    )
    for skill_id, path, sha256 in rows.all():
        resources.setdefault(str(skill_id), []).append([path, sha256])
    return [
        {
            "id": str(skill.id),
            "version": skill.version_number,
            "digest": _digest([skill.raw_name, skill.description, skill.compatibility, skill.content]),
            "resources": resources.get(str(skill.id), []),
            "load_mode": "always" if skill.always_load else "progressive",
        }
        for skill in sorted(resolved, key=lambda skill: str(skill.id))
    ]


async def _prompts_state(
    db: AsyncSession, agent: Any, overrides: EvaluationOverrides, prompt_pins: Mapping[str, object] | None
) -> list[dict[str, Any]]:
    """The attached prompts the run sends, in the order it sends them, with the
    name and description their heading shows.

    A run whose overrides carry the prompt fragment sends the prompts it pins
    (*prompt_pins*, the run's ``prompt_versions``), in pin order: their content
    is the pinned version, and the fragment's own digest is recorded beside them
    (``prompt_fragment_digest``). Otherwise the turn sends the attached prompts
    live (``load_attached_prompts``: oldest first, empty ones dropped), so their
    content is digested here.
    """
    from app.models.prompt import Prompt
    from app.services.builtin_tools.prompting import load_attached_prompts

    if not overrides.has("prompt_fragment"):
        return [
            {
                "id": str(prompt.id),
                "name": prompt.name,
                "description": prompt.description or "",
                "content_digest": _digest(prompt.content),
            }
            for prompt in await load_attached_prompts(db, agent.prompt_ids)
        ]
    prompt_ids = [str(pid) for pid in prompt_pins or ()]
    if not prompt_ids:
        return []
    rows = await db.execute(select(Prompt.id, Prompt.name, Prompt.description).where(Prompt.id.in_(prompt_ids)))
    by_id = {str(pid): (name, description) for pid, name, description in rows.all()}
    return [
        {"id": pid, "name": by_id[pid][0], "description": by_id[pid][1] or ""} for pid in prompt_ids if pid in by_id
    ]


async def _knowledge_bases_state(db: AsyncSession, agent: Any, overrides: EvaluationOverrides) -> list[dict[str, Any]]:
    """The bound knowledge bases as the prompt lists them: name, description,
    and whether the agent may write to each (its grant, unless the knowledge
    base's content is locked). Their content is ``kb_state``."""
    from app.api.v1.helpers import content_locked_knowledge_base_ids
    from app.models.knowledge_base import KnowledgeBase

    kb_ids = [str(kid) for kid in without(agent.knowledge_base_ids, overrides.get("removed_knowledge_base_ids"))]
    if not kb_ids:
        return []
    kbs = list((await db.execute(select(KnowledgeBase).where(KnowledgeBase.id.in_(kb_ids)))).scalars().all())
    granted = set(agent.writable_knowledge_base_ids)
    locks = await content_locked_knowledge_base_ids(db, [kb for kb in kbs if str(kb.id) in granted])
    by_id = {str(kb.id): kb for kb in kbs}
    # In the agent's order: the prompt lists them so.
    return [
        {
            "id": kb_id,
            "name": by_id[kb_id].name,
            "description": by_id[kb_id].description or "",
            "write_grant": kb_id in granted,
            "lock": locks.get(kb_id),
        }
        for kb_id in kb_ids
        if kb_id in by_id
    ]


async def _organization_summary_digest(db: AsyncSession, agent: Any) -> str | None:
    """A digest of the organization block that opens the prompt, ``None`` when
    none is sent: its identity and category index, rendered without the counts
    that move with every tracked item or imported asset."""
    from app.services.organization.injection import effective_for, render_summary
    from app.services.organization.profile import current_version

    if not await effective_for(db, agent=agent):
        return None
    row = await current_version(db)
    return _digest(render_summary(row)) if row is not None else None


async def _fleet_digest(db: AsyncSession, agent: Any) -> str | None:
    """A digest of the fleet blocks of the prompt (autonomy level and
    instructions, who reads which facts), ``None`` outside any fleet. Read as
    the evaluated turn reads them: the agent heads its own chain."""
    from app.services.fleet_autonomy import turn_fleet_autonomy_block, turn_fleet_id
    from app.services.fleet_source_holders import fleet_source_holders_block

    chain = [str(agent.id)]
    autonomy = await turn_fleet_autonomy_block(db, agent, chain)
    if not autonomy:
        return None
    sources = await fleet_source_holders_block(db, agent, await turn_fleet_id(db, agent, chain))
    return _digest([autonomy, sources or ""])


async def load_agent_run_state(
    db: AsyncSession,
    agent: Any,
    overrides: EvaluationOverrides = EMPTY_OVERRIDES,
    *,
    owner_id: str | None = None,
    require_tool_approval: bool = False,
    prompt_pins: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """The run state of *agent*: what its evaluated turn sends to the model
    beyond the pinned versions (see the module docstring).

    *owner_id* is the evaluation's owner, whose visibility resolves the skills
    of an agent with no owner; *prompt_pins* is the run's ``prompt_versions``.
    ``approve_tool_calls`` is read only when the run holds tool calls for
    approval (*require_tool_approval*): otherwise the gate is off and the
    setting changes nothing.
    """
    from app.models.general_assistant_config import chat_loop_max_iterations
    from app.services.builtin_tool_release_notice import DISMISSED_CONFIG_KEY
    from app.services.fleet_runs import fleet_run_defaults, member_budget_overrides
    from app.services.organization.injection import normalize_mode

    state: dict[str, Any] = {
        "agent": {
            "name": agent.name,
            "description": agent.description or "",
            "slug": agent.slug,
            "user_id": str(agent.user_id) if agent.user_id else None,
            "is_company_managed": bool(agent.is_company_managed),
            "is_builtin": bool(agent.is_builtin),
        },
        "prompts": await _prompts_state(db, agent, overrides, prompt_pins),
        "skills": await _skills_state(db, agent, overrides, owner_id),
        "knowledge_bases": await _knowledge_bases_state(db, agent, overrides),
        # Less the notice dismissals the agent page writes there: no turn reads them.
        "config": {key: value for key, value in (agent.config or {}).items() if key != DISMISSED_CONFIG_KEY},
        "budget": member_budget_overrides(agent.budget_config, await fleet_run_defaults(db, agent)).to_dict(),
        "reasoning_effort": await turn_reasoning_effort(db, agent, overrides),
        "max_iterations": chat_loop_max_iterations(await agent_turn_max_iterations(db, agent, overrides)),
        # The mode gates the organization tools; the summary is the block
        # that opens the prompt when the cascade with the platform resolves on.
        "organization_context": {
            "mode": normalize_mode(agent.organization_context_mode),
            "summary_digest": await _organization_summary_digest(db, agent),
        },
        "fleet_digest": await _fleet_digest(db, agent),
    }
    if overrides.has("prompt_fragment"):
        state["prompt_fragment_digest"] = _digest(overrides.get("prompt_fragment") or "")
    output_format = agent.output_format or DEFAULT_OUTPUT_FORMAT
    if output_format != DEFAULT_OUTPUT_FORMAT:
        state["output_format"] = output_format
    # Sent after the agent's own persona only: a run that pins its persona
    # sends the pinned text alone.
    notes = (agent.customer_notes or "").strip()
    if notes and not overrides.has("persona"):
        state["customer_notes_digest"] = _digest(notes)
    if require_tool_approval:
        from app.services.hitl_whitelist import resolve_approve_tool_calls

        state["approve_tool_calls"] = await resolve_approve_tool_calls(db, agent)
    return state


async def capture_run_state(
    db: AsyncSession,
    agent: Any,
    overrides: EvaluationOverrides = EMPTY_OVERRIDES,
    *,
    owner_id: str | None = None,
    require_tool_approval: bool = False,
    prompt_pins: Mapping[str, object] | None = None,
) -> dict[str, Any] | None:
    """:func:`load_agent_run_state` in a savepoint, ``None`` when it cannot be read.

    A run without its state reuses nothing: its answers would be matched
    against a fingerprint that does not say what produced them.
    """
    try:
        async with db.begin_nested():
            return await load_agent_run_state(
                db,
                agent,
                overrides,
                owner_id=owner_id,
                require_tool_approval=require_tool_approval,
                prompt_pins=prompt_pins,
            )
    except Exception as err:
        logger.warning("Failed to read the run state of agent %s: %s", getattr(agent, "id", None), err)
        return None
