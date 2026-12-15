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

"""Operator overrides of built-in assignments (#5350, slice 1).

A built-in assignment is rewritten from its seed on every boot
(``seed.seed_builtin_assignments``), so an operator's tuning of it used to be
refused (``Cannot edit assignments on built-in agents.``) or, written straight on
the row, lost at the next restart. This module is the supported layer:

- the operator's value of an EXECUTION setting is stored apart from the seeded row
  (``BuiltinAssignmentOverride``, keyed by agent slug + assignment name, the seed's key);
- the seed lays it back over the row after every rewrite (:func:`apply_assignment_override`),
  so it survives boots and product updates;
- the seeded definition (prompt, trigger type, events and filters, gates) stays read-only;
- a field reset drops it from the override and the next write or boot restores the seed.

Fields: :data:`ASSIGNMENT_OVERRIDE_FIELDS` (columns) and :data:`TRIGGER_OVERRIDE_KEYS`
(keys of ``trigger_config``).

Slice 2: organization notes on a built-in skill (``AgentSkill.customer_notes``), appended
to the seeded body at load (:func:`skill_content_with_notes`); the other fields of a
built-in skill stay locked (:data:`BUILTIN_SKILL_WRITABLE_FIELDS`). Persona notes already
exist (``Agent.customer_notes``, ``services.builtin_customer_layer``).

Slice 3: an operator's own assignment on a built-in agent (``Assignment.operator_added``),
kept by the seed's stale pass and writable by whoever may manage the agent
(:func:`is_operator_assignment`).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from app.services.assignment_dispatch import (MAX_CONCURRENCY_CAP,
                                              MAX_CONCURRENT_RUNS_KEY,
                                              WORK_ITEM_MAX_CONCURRENT_RUNS)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Assignment columns an operator may override on a built-in assignment.
ASSIGNMENT_OVERRIDE_FIELDS: frozenset[str] = frozenset(
    {"max_iterations", "timeout_seconds", "wait_policy", "max_retries", "retry_on_failure"}
)
#: ``trigger_config`` keys an operator may override on a built-in assignment.
TRIGGER_OVERRIDE_KEYS: frozenset[str] = frozenset({MAX_CONCURRENT_RUNS_KEY})
#: Every override name, as written in ``BuiltinAssignmentOverride.overrides``.
OVERRIDE_NAMES: frozenset[str] = ASSIGNMENT_OVERRIDE_FIELDS | TRIGGER_OVERRIDE_KEYS

#: Bounds, the same as the generic write paths.
_TIMEOUT_MAX_SECONDS = 3600
_MAX_RETRIES_MAX = 10


class OverrideError(ValueError):
    """An override value refused, with a message an API or a tool returns as is."""


def _whole(name: str, value: object, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise OverrideError(f"{name} must be a whole number from {low} to {high}.")
    return value


def normalize_override_value(name: str, value: object, *, trigger_type: str | None = None) -> Any:
    """The canonical value of override *name*, or :class:`OverrideError`.

    ``None`` is a value for ``max_iterations`` and ``wait_policy`` (inherit the
    agent's, then the platform's), as on any assignment.
    """
    if name not in OVERRIDE_NAMES:
        raise OverrideError(
            f"{name} cannot be overridden on a built-in assignment; allowed: {', '.join(sorted(OVERRIDE_NAMES))}."
        )
    if name == "max_iterations":
        if value is None:
            return None
        from app.models.general_assistant_config import MAX_ITERATIONS_CEILING

        return _whole(name, value, 1, MAX_ITERATIONS_CEILING)
    if name == "timeout_seconds":
        return _whole(name, value, 0, _TIMEOUT_MAX_SECONDS)
    if name == "max_retries":
        return _whole(name, value, 0, _MAX_RETRIES_MAX)
    if name == "retry_on_failure":
        if not isinstance(value, bool):
            raise OverrideError("retry_on_failure must be true or false.")
        return value
    if name == "wait_policy":
        from app.tools.wait_policy import normalize_wait_policy_override

        try:
            return normalize_wait_policy_override(value)
        except ValueError as exc:
            raise OverrideError(str(exc)) from exc
    # max_concurrent_runs: a work-item inbox has its own, tighter ceiling.
    high = WORK_ITEM_MAX_CONCURRENT_RUNS if trigger_type == "work_item" else MAX_CONCURRENCY_CAP
    return _whole(name, value, 1, high)


def normalize_overrides(values: dict[str, Any], *, trigger_type: str | None = None) -> dict[str, Any]:
    """Every value of *values* in canonical form, or :class:`OverrideError` on the first bad one."""
    return {name: normalize_override_value(name, value, trigger_type=trigger_type) for name, value in values.items()}


def apply_assignment_override(assignment: Any, overrides: dict[str, Any] | None) -> list[str]:
    """Lay *overrides* over *assignment* (in place); the names applied.

    Called by the seed after it rewrites the row and by the write paths after an
    override is stored. A name the current release no longer knows is skipped, so a
    stored override never breaks a boot.
    """
    applied: list[str] = []
    for name, value in (overrides or {}).items():
        if name in ASSIGNMENT_OVERRIDE_FIELDS:
            setattr(assignment, name, value)
            applied.append(name)
        elif name in TRIGGER_OVERRIDE_KEYS:
            config = dict(assignment.trigger_config) if isinstance(assignment.trigger_config, dict) else {}
            config[name] = value
            assignment.trigger_config = config
            applied.append(name)
    return applied


def seeded_value(seed_entry: dict[str, Any] | None, name: str) -> Any:
    """The value the seed gives override *name*, read from its ``BUILTIN_ASSIGNMENTS`` entry."""
    from app.services.assignment_dispatch import seeded_trigger_config

    data = seed_entry or {}
    if name in TRIGGER_OVERRIDE_KEYS:
        return seeded_trigger_config(data.get("trigger_type"), data.get("trigger_config")).get(name)
    defaults: dict[str, Any] = {"timeout_seconds": 300, "max_retries": 3, "retry_on_failure": False}
    return data.get(name, defaults.get(name))


def seed_entry_for(agent_slug: str | None, assignment_name: str | None) -> dict[str, Any] | None:
    """The ``BUILTIN_ASSIGNMENTS`` entry of a seeded assignment, else ``None``."""
    from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS

    for data in BUILTIN_ASSIGNMENTS:
        if data.get("agent_slug") == agent_slug and data.get("name") == assignment_name:
            return data
    return None


def is_seeded_assignment(agent: Any, assignment: Any) -> bool:
    """Whether *assignment* is a seeded row of the built-in *agent* (an override may be written on it)."""
    return (
        bool(getattr(agent, "is_builtin", False))
        and seed_entry_for(getattr(agent, "slug", None), getattr(assignment, "name", None)) is not None
    )


def override_only_trigger_change(stored: object, sent: object) -> dict[str, Any] | None:
    """The trigger override keys a ``trigger_config`` write changes, when it changes nothing else.

    ``None`` when *sent* differs from *stored* outside :data:`TRIGGER_OVERRIDE_KEYS` (a
    change of the seeded definition) or is not an object. A key absent from *sent* keeps
    its stored value.
    """
    if not isinstance(sent, dict):
        return None
    base = dict(stored) if isinstance(stored, dict) else {}
    rest_stored = {k: v for k, v in base.items() if k not in TRIGGER_OVERRIDE_KEYS}
    rest_sent = {k: v for k, v in sent.items() if k not in TRIGGER_OVERRIDE_KEYS}
    if rest_sent and rest_sent != rest_stored:
        return None
    return {k: sent[k] for k in TRIGGER_OVERRIDE_KEYS if k in sent}


async def load_override(db: AsyncSession, agent_slug: str, assignment_name: str) -> Any:
    """The stored override row of one seeded assignment, else ``None``."""
    from app.models.builtin_override import BuiltinAssignmentOverride

    res = await db.execute(
        select(BuiltinAssignmentOverride).where(
            BuiltinAssignmentOverride.agent_slug == agent_slug,
            BuiltinAssignmentOverride.assignment_name == assignment_name,
        )
    )
    return res.scalars().first()


async def reapply_builtin_assignment_overrides(db: AsyncSession) -> int:
    """Lay every stored override back over its seeded row, right after the boot's seed; the rows changed.

    The seed (``seed.seed_builtin_assignments``) rewrites each built-in assignment from
    its definition; this pass, run by provisioning in the same boot, gives the operator's
    execution settings back. An override of an assignment the seed no longer defines is
    kept (it applies again if the assignment comes back) and ignored. Commits.
    """
    from app.models.agent import Agent
    from app.models.assignment import Assignment
    from app.models.builtin_override import BuiltinAssignmentOverride

    rows = (await db.execute(select(BuiltinAssignmentOverride))).scalars().all()
    changed = 0
    for row in rows:
        if seed_entry_for(row.agent_slug, row.assignment_name) is None:
            continue
        target = (
            (
                await db.execute(
                    select(Assignment)
                    .join(Agent, Agent.id == Assignment.agent_id)
                    .where(
                        Agent.slug == row.agent_slug,
                        Agent.is_builtin.is_(True),
                        Assignment.name == row.assignment_name,
                    )
                    .order_by(Assignment.created_at)
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if target is not None and apply_assignment_override(target, dict(row.overrides or {})):
            changed += 1
    if changed:
        await db.commit()
        logger.info("Kept the operator's overrides on %d built-in assignment(s)", changed)
    return changed


async def write_override(
    db: AsyncSession,
    *,
    agent: Any,
    assignment: Any,
    values: dict[str, Any],
    reset: list[str] | tuple[str, ...] = (),
    user_id: uuid.UUID | None,
) -> dict[str, Any]:
    """Store *values* (canonical) and drop *reset* on the override of *assignment*; apply the result.

    A reset name takes the seed's value again on the row now, not only at the next boot.
    Returns the override as stored after the write (empty: no row kept).
    """
    from app.models.builtin_override import BuiltinAssignmentOverride

    unknown = sorted(set(reset) - OVERRIDE_NAMES)
    if unknown:
        raise OverrideError(f"Unknown override(s) to reset: {', '.join(unknown)}.")
    slug, name = agent.slug, assignment.name
    row = await load_override(db, slug, name)
    current = dict(row.overrides or {}) if row is not None else {}
    current.update(values)
    for field in reset:
        current.pop(field, None)
    seed_entry = seed_entry_for(slug, name)
    for field in reset:
        if field in values:
            continue
        restored = seeded_value(seed_entry, field)
        apply_assignment_override(assignment, {field: restored})
        if field in TRIGGER_OVERRIDE_KEYS and restored is None and isinstance(assignment.trigger_config, dict):
            config = dict(assignment.trigger_config)
            config.pop(field, None)
            assignment.trigger_config = config
    apply_assignment_override(assignment, values)
    if current:
        if row is None:
            row = BuiltinAssignmentOverride(agent_slug=slug, assignment_name=name, overrides=current)
            db.add(row)
        else:
            row.overrides = current
        row.updated_by_user_id = user_id
    elif row is not None:
        await db.delete(row)
    return current


def override_view(agent: Any, assignment: Any, overrides: dict[str, Any] | None) -> dict[str, Any]:
    """Per overridable field: the seeded value, the override (when set) and the effective value."""
    seed_entry = seed_entry_for(getattr(agent, "slug", None), getattr(assignment, "name", None))
    stored = overrides or {}
    view: dict[str, Any] = {}
    for name in sorted(OVERRIDE_NAMES):
        if name in TRIGGER_OVERRIDE_KEYS:
            config = assignment.trigger_config if isinstance(assignment.trigger_config, dict) else {}
            effective = config.get(name)
        else:
            effective = getattr(assignment, name, None)
        entry: dict[str, Any] = {"seeded": seeded_value(seed_entry, name), "effective": effective}
        if name in stored:
            entry["override"] = stored[name]
        view[name] = entry
    return view


# --- Slice 2: organization notes on a built-in skill -------------------------

#: Upper bound of the organization notes appended to a built-in skill (as for an agent).
SKILL_NOTES_MAX_CHARS = 4000
#: The heading the notes open with in the loaded skill.
SKILL_NOTES_HEADING = "## Organization notes (set by this organization's administrators)"
#: The only fields a write may change on a built-in skill: the seed rewrites the rest.
BUILTIN_SKILL_WRITABLE_FIELDS: frozenset[str] = frozenset({"customer_notes", "enabled", "hide_from_chat"})


def is_builtin_skill(skill: Any) -> bool:
    """Whether *skill* is a seeded built-in skill."""
    return "builtin" in (getattr(skill, "tags", None) or [])


def normalize_skill_notes(value: object) -> str | None:
    """The stored form of skill organization notes (``None`` clears them), or :class:`OverrideError`."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise OverrideError("customer_notes must be text.")
    text = value.strip()
    if len(text) > SKILL_NOTES_MAX_CHARS:
        raise OverrideError(f"customer_notes holds at most {SKILL_NOTES_MAX_CHARS} characters.")
    return text or None


def builtin_skill_locked_fields(sent: dict[str, Any], skill: Any) -> list[str]:
    """Fields *sent* would change on a built-in *skill* outside the writable ones, sorted.

    A client re-sends whole forms, so a field sent with its stored value is not a change.
    """
    locked = []
    for name, value in sent.items():
        if name in BUILTIN_SKILL_WRITABLE_FIELDS or name == "commit_message":
            continue
        if value != getattr(skill, name, None):
            locked.append(name)
    return sorted(locked)


def builtin_skill_refusal(fields: list[str]) -> str:
    """The refusal naming the locked fields of a built-in skill and what may be set."""
    allowed = ", ".join(sorted(BUILTIN_SKILL_WRITABLE_FIELDS))
    if not fields:
        return f"Built-in skills cannot be modified, except {allowed}."
    return (
        f"Built-in skills cannot be modified: {', '.join(fields)} "
        f"{'is' if len(fields) == 1 else 'are'} rewritten by each release. Set {allowed} "
        "instead (organization notes are appended to the seeded body), or fork the skill."
    )


def skill_content_with_notes(content: str, notes: str | None) -> str:
    """*content* with a built-in skill's organization notes appended after it."""
    text = (notes or "").strip()
    if not text:
        return content
    return f"{(content or '').rstrip()}\n\n{SKILL_NOTES_HEADING}\n{text[:SKILL_NOTES_MAX_CHARS]}"


# --- Slice 3: operator assignments on a built-in agent ----------------------


def is_operator_assignment(agent: Any, assignment: Any) -> bool:
    """Whether *assignment* is an operator's own assignment on the built-in *agent*.

    Marked at creation and never a seed row (a seeded name is refused at creation),
    so the seed keeps it and its manager edits or deletes it like any assignment.
    """
    return (
        bool(getattr(agent, "is_builtin", False))
        and bool(getattr(assignment, "operator_added", False))
        and not is_seeded_assignment(agent, assignment)
    )


def operator_assignment_name_error(agent: Any, name: str | None) -> str | None:
    """Refusal when an operator assignment on the built-in *agent* would take a seeded name."""
    if seed_entry_for(getattr(agent, "slug", None), name) is not None:
        return (
            f"'{name}' is a built-in assignment of this agent: tune it with its overrides "
            "instead, or give your assignment another name."
        )
    return None
