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

"""A variant as a run stores it, and as the turn applies it (dev-docs/evaluation-variants.md, D7, 6.3).

:func:`resolve_snapshot` freezes a variant when its runs are created: its name,
revision and changes, each element change with the element's name, and a
skill text with the description its substitute keeps. The engine builds a
run's overrides from that snapshot, never from the variant's row, so editing or
deleting the variant changes no run already created.

:func:`variant_overrides` applies the snapshot over the run's snapshot
overrides, entry by entry, never key by key: a ``pin`` or ``remove`` on one
Prompt or skill leaves every other one as the run's version snapshot has it.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.evaluation import EvaluationRun, EvaluationVariant
from app.models.prompt import Prompt
from app.models.prompt_version import PromptVersion
from app.models.skill_version import SkillVersion
from app.services.evaluation.variants.ops import Change, check_changes


class VariantUnavailableError(Exception):
    """A run's variant can no longer be applied (a version it pins is gone): the run fails, naming it."""


async def resolve_snapshot(db: AsyncSession, variant: EvaluationVariant) -> dict[str, object]:
    """What a run of *variant* stores in ``variant_snapshot`` (D7).

    ``{"name", "revision", "changes"}``; each change is the stored
    ``{op, target, value?}``, plus ``name`` for a Prompt or skill target, and
    ``description`` for a skill whose text the variant sets.
    """
    changes = check_changes(list(variant.changes or []))
    prompt_ids = {c.target.element_id for c in changes if c.target.kind == "prompt"}
    skill_ids = {c.target.element_id for c in changes if c.target.kind == "skill"}
    prompts = (
        dict((await db.execute(select(Prompt.id, Prompt.name).where(Prompt.id.in_(prompt_ids)))).tuples().all())
        if prompt_ids
        else {}
    )
    skills = (
        {
            row.id: row
            for row in (
                await db.execute(
                    select(AgentSkill.id, AgentSkill.name, AgentSkill.description).where(AgentSkill.id.in_(skill_ids))
                )
            ).all()
        }
        if skill_ids
        else {}
    )
    resolved: list[dict[str, object]] = []
    for change in changes:
        stored = change.as_dict()
        element_id = change.target.element_id
        if change.target.kind == "prompt" and element_id in prompts:
            stored["name"] = prompts[element_id]
        if change.target.kind == "skill" and element_id in skills:
            stored["name"] = skills[element_id].name
            if change.op == "set":
                stored["description"] = skills[element_id].description or ""
        resolved.append(stored)
    return {"name": variant.name, "revision": variant.revision, "changes": resolved}


def snapshot_changes(snapshot: Mapping[str, object] | None) -> list[Change]:
    """The checked changes of a stored snapshot; ``[]`` for the reference."""
    raw = (snapshot or {}).get("changes")
    return check_changes([dict(item) for item in raw]) if isinstance(raw, list) and raw else []


def fingerprint_part(snapshot: Mapping[str, object] | None) -> list[dict[str, object]] | None:
    """The part of a result's reuse fingerprint a variant adds (D10); ``None`` for the reference.

    The changes as applied, without the names shown beside them: a variant
    renamed, or an element renamed, still produces the same answers.
    """
    changes = snapshot_changes(snapshot)
    return [change.as_dict() for change in changes] or None


async def _persona_version(db: AsyncSession, agent_id: uuid.UUID, version: int) -> str:
    content = await db.scalar(
        select(PromptVersion.content).where(PromptVersion.agent_id == agent_id, PromptVersion.version_number == version)
    )
    if content is None:
        raise VariantUnavailableError(f"The variant pins persona version {version}, which no longer exists")
    return content


async def _prompt_fragment(db: AsyncSession, run: EvaluationRun, changes: list[Change]) -> str:
    """The attached Prompts the run's snapshot pins, with the variant's ``pin`` and ``remove`` applied."""
    from app.services.evaluation_engine import _build_versioned_prompts_fragment, versioned_prompt_snapshots

    if any(change.target.kind == "prompts" for change in changes):
        return ""
    pinned, missing = await versioned_prompt_snapshots(db, run.prompt_versions)
    if missing:
        raise VariantUnavailableError("Prompt version(s) missing: " + ", ".join(missing))
    removed = {c.target.element_id for c in changes if c.op == "remove" and c.target.kind == "prompt"}
    pins = {c.target.element_id: int(c.value) for c in changes if c.op == "pin" and c.target.kind == "prompt"}  # type: ignore[call-overload]
    if not {*removed, *pins} <= {prompt.prompt_id for prompt in pinned}:
        raise VariantUnavailableError("The variant changes a Prompt the run's version snapshot does not attach")
    parts: list[tuple[str, str | None, str]] = []
    for prompt in pinned:
        if prompt.prompt_id in removed:
            continue
        content = prompt.content
        if prompt.prompt_id in pins:
            version = pins[prompt.prompt_id]
            pinned_content = await db.scalar(
                select(PromptVersion.content).where(
                    PromptVersion.prompt_id == prompt.prompt_id, PromptVersion.version_number == version
                )
            )
            if pinned_content is None:
                raise VariantUnavailableError(f"Prompt '{prompt.name}' has no version {version} any more")
            content = pinned_content
        parts.append((prompt.name, prompt.description, content))
    return _build_versioned_prompts_fragment(parts) if parts else ""


async def variant_overrides(
    db: AsyncSession,
    run: EvaluationRun,
    agent: Agent,
    overrides: Mapping[str, object],
    snapshot: Mapping[str, object],
) -> dict[str, object]:
    """*overrides* (the run's version snapshot) with *snapshot*'s changes applied (6.3).

    Scalar keys (``persona``, ``guardrails``, ``temperature``,
    ``reasoning_effort``, ``max_iterations``) take the variant's value; map keys
    (``skill_versions``, ``skill_substitutes``) merge entry by entry; the
    removed skills are a union; ``prompt_fragment`` is rebuilt once, after every
    Prompt change. :class:`VariantUnavailableError` names a pinned version
    that no longer exists.
    """
    from app.services.builtin_tools import SkillSubstitute

    changes = snapshot_changes(snapshot)
    applied = dict(overrides)
    stored = {str(item.get("target")): item for item in snapshot.get("changes") or [] if isinstance(item, dict)}  # type: ignore[attr-defined]
    skill_versions = dict(applied.get("skill_versions") or {})  # type: ignore[call-overload]
    substitutes = dict(applied.get("skill_substitutes") or {})  # type: ignore[call-overload]
    removed_skills = [str(skill_id) for skill_id in applied.get("skill_ids_removed") or []]  # type: ignore[attr-defined]
    for change in changes:
        kind, element_id = change.target.kind, change.target.element_id
        if kind in ("temperature", "reasoning_effort", "max_iterations", "guardrails"):
            applied[kind] = change.value
        elif kind == "persona":
            if change.op == "set":
                applied["persona"] = change.value
            elif change.op == "remove":
                applied["persona"] = ""
            else:
                applied["persona"] = await _persona_version(db, agent.id, int(change.value))  # type: ignore[call-overload]
        elif kind == "skills":
            removed_skills += [str(skill_id) for skill_id in agent.skill_ids or []]
        elif kind == "skill" and element_id is not None:
            if change.op == "remove":
                removed_skills.append(str(element_id))
            elif change.op == "pin":
                version = int(change.value)  # type: ignore[call-overload]
                exists = await db.scalar(
                    select(SkillVersion.id).where(
                        SkillVersion.skill_id == element_id, SkillVersion.version_number == version
                    )
                )
                if exists is None:
                    raise VariantUnavailableError(f"Skill {element_id} has no version {version} any more")
                skill_versions[str(element_id)] = version
            else:
                entry = stored.get(change.target.key, {})
                substitutes[str(element_id)] = SkillSubstitute(
                    name=str(entry.get("name") or element_id),
                    description=str(entry.get("description") or ""),
                    content=str(change.value),
                )
    if any(change.target.kind in ("prompt", "prompts") for change in changes):
        applied["prompt_fragment"] = await _prompt_fragment(db, run, changes)
    if skill_versions:
        applied["skill_versions"] = skill_versions
    if substitutes:
        applied["skill_substitutes"] = substitutes
    if removed_skills:
        applied["skill_ids_removed"] = list(dict.fromkeys(removed_skills))
    return applied
