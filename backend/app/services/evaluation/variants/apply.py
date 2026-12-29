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

The engine applies a run's ``variant_snapshot``, never the variant's row, so an edit or a deletion changes no run already created.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.evaluation import EvaluationRun, EvaluationVariant
from app.models.prompt_version import PromptVersion
from app.models.skill_version import SkillVersion
from app.services.evaluation.overrides import REMOVED_ELEMENT_KEYS, EvaluationOverrides
from app.services.evaluation.variants.ops import KIND_LABELS, Change, ChangeRefusedError, check_changes
from app.services.evaluation.variants.resolve import bound_elements, check_removals, element_names


class VariantUnavailableError(Exception):
    """A run's variant can no longer be applied (a version it pins is gone): the run fails, naming it."""


async def resolve_snapshot(db: AsyncSession, variant: EvaluationVariant) -> dict[str, object]:
    """What a run of *variant* stores in ``variant_snapshot`` (D7).

    ``{"name", "revision", "changes"}``; each change is the stored
    ``{op, target, value?}``, plus ``name`` for a target naming a row of this
    instance, and ``description`` for a skill whose text the variant sets.
    """
    changes = check_changes(list(variant.changes or []))
    names = await element_names(db, (change.target for change in changes))
    substituted = {c.target.element_id for c in changes if c.target.kind == "skill" and c.op == "set"}
    descriptions = (
        dict(
            (await db.execute(select(AgentSkill.id, AgentSkill.description).where(AgentSkill.id.in_(substituted))))
            .tuples()
            .all()
        )
        if substituted
        else {}
    )
    resolved: list[dict[str, object]] = []
    for change in changes:
        stored = change.as_dict()
        if change.target.key in names:
            stored["name"] = names[change.target.key]
            element_id = change.target.element_id
            if isinstance(element_id, uuid.UUID) and element_id in substituted:
                stored["description"] = descriptions.get(element_id) or ""
        resolved.append(stored)
    return {"name": variant.name, "revision": variant.revision, "changes": resolved}


def snapshot_changes(snapshot: Mapping[str, object] | None) -> list[Change]:
    """The checked changes of a stored snapshot; ``[]`` for the reference."""
    raw = (snapshot or {}).get("changes")
    return check_changes([dict(item) for item in raw]) if isinstance(raw, list) and raw else []


def _stored_changes(snapshot: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    """The snapshot's stored changes by target, with the names resolved when the runs were created."""
    raw = snapshot.get("changes")
    return {str(item.get("target")): item for item in raw if isinstance(item, Mapping)} if isinstance(raw, list) else {}


def _substitute_label(entry: Mapping[str, object], element_id: object) -> tuple[str, str]:
    """The name and description a substituted skill is shown to the model with."""
    return str(entry.get("name") or element_id), str(entry.get("description") or "")


def fingerprint_part(snapshot: Mapping[str, object] | None) -> list[dict[str, object]] | None:
    """The part of a result's reuse fingerprint a variant adds (D10); ``None`` for the reference.

    What reaches the model: a skill's text with the name and description it is shown with. A variant or
    Prompt name does not (the Prompt fragment is built from the run's own snapshot), so renaming one keeps the part.
    """
    changes = snapshot_changes(snapshot)
    stored = _stored_changes(snapshot or {})
    part: list[dict[str, object]] = []
    for change in changes:
        item = change.as_dict()
        if change.target.kind == "skill" and change.op == "set":
            item["name"], item["description"] = _substitute_label(
                stored.get(change.target.key, {}), change.target.element_id
            )
        part.append(item)
    return part or None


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

    Map keys merge entry by entry, never key by key: a change to one Prompt or skill leaves the others as the
    run's version snapshot has them; a removed element joins its kind's list. An element the agent no longer
    binds fails the run: removing it would measure nothing; so does a removal the agent's pipeline or
    its other groups now make unmeasurable (:func:`check_removals`).
    """
    from app.services.builtin_tools import SkillSubstitute

    changes = snapshot_changes(snapshot)
    applied = dict(overrides)
    current = EvaluationOverrides(overrides)
    stored = _stored_changes(snapshot)
    skill_versions = dict(current.get("skill_versions") or {})  # type: ignore[call-overload]
    substitutes = dict(current.get("skill_substitutes") or {})  # type: ignore[call-overload]
    removed_skills = [str(skill_id) for skill_id in current.get("skill_ids_removed") or []]  # type: ignore[attr-defined]
    removed: dict[str, list[str]] = {}
    for change in changes:
        kind, element_id = change.target.kind, change.target.element_id
        if kind in REMOVED_ELEMENT_KEYS:
            if str(element_id) not in bound_elements(agent, kind):
                raise VariantUnavailableError(f"The agent no longer binds {KIND_LABELS[kind]} '{element_id}'")
            removed.setdefault(REMOVED_ELEMENT_KEYS[kind], []).append(str(element_id))
        elif kind in ("temperature", "reasoning_effort", "max_iterations", "guardrails"):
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
                name, description = _substitute_label(stored.get(change.target.key, {}), element_id)
                substitutes[str(element_id)] = SkillSubstitute(
                    name=name, description=description, content=str(change.value)
                )
    if any(change.target.kind in ("prompt", "prompts") for change in changes):
        applied["prompt_fragment"] = await _prompt_fragment(db, run, changes)
    if skill_versions:
        applied["skill_versions"] = skill_versions
    if substitutes:
        applied["skill_substitutes"] = substitutes
    if removed_skills:
        applied["skill_ids_removed"] = list(dict.fromkeys(removed_skills))
    if removed:
        try:
            await check_removals(db, agent, changes)
        except ChangeRefusedError as refused:
            raise VariantUnavailableError(str(refused)) from refused
    for key, ids in removed.items():
        already = [str(element) for element in current.get(key) or []]  # type: ignore[attr-defined]
        applied[key] = list(dict.fromkeys([*already, *ids]))
    return applied
