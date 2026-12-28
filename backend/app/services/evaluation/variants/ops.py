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

"""The closed catalog of changes a variant makes to its agent (dev-docs/evaluation-variants.md, D3).

A change is ``{op, target, value?}``. ``op`` and the kind of ``target`` select
one :class:`OpSpec`, which says what the value must be and whether an LLM Only
evaluation can apply it; a pair outside the catalog is refused, never read as a
free patch over agent columns. This module checks the shape of a change and of a
variant's change list, with no database: whether the target is the agent's and
the change changes something is :mod:`.resolve`'s.

Phase 1 ops: ``set`` a value or a text, ``pin`` a stored version, ``remove`` the
persona, a Prompt, a skill, or all Prompts or skills. Phase 3: ``remove`` a
built-in tool group, a custom tool, an MCP server, a knowledge base, an
integration provider or a handover agent.
"""

from __future__ import annotations

import math
import re
import uuid
from dataclasses import dataclass
from typing import Literal

from app.llm.model_capabilities import EFFORT_LEVELS
from app.models.general_assistant_config import MAX_ITERATIONS_CEILING
from app.services.evaluation.overrides import REMOVED_ELEMENT_KEYS
from app.services.skill_source import SKILL_CONTENT_MAX_BYTES

Op = Literal["set", "pin", "remove"]
OPS: tuple[Op, ...] = ("set", "pin", "remove")
REMOVE: Op = "remove"

# The label of the agent as configured in run tags and on the effects card: no
# variant may take it (compared trimmed and case-insensitive).
REFERENCE_LABEL = "As configured"

MAX_CHANGES_PER_VARIANT = 20
# A persona or guardrails text, as the longest system prompt a bare-model
# subject takes (``CreateExternalSubjectRequest.system_prompt``).
MAX_TEXT_LENGTH = 100_000
TEMPERATURE_RANGE = (0.0, 2.0)

# Targets with no element id; the element kinds named ``<kind>:<uuid>``, a row of
# this instance; and those named ``<kind>:<name>``, the same on every instance
# (a built-in tool group, an integration provider).
SCALAR_TARGETS = ("temperature", "reasoning_effort", "max_iterations", "persona", "guardrails", "prompts", "skills")
UUID_ELEMENT_KINDS = ("prompt", "skill", "custom_tool", "mcp_server", "knowledge_base", "handover")
NAMED_ELEMENT_KINDS = ("builtin_tool", "integration")
_ELEMENT_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,99}")
# A custom integration's provider is stored ``custom:<slug>`` (``normalize_custom_provider_slug``).
_ELEMENT_NAMES = {
    "builtin_tool": _ELEMENT_NAME,
    "integration": re.compile(rf"(?:custom:)?{_ELEMENT_NAME.pattern}"),
}
# A group target and the element kind of its members: a variant never holds both.
GROUP_MEMBERS = {"prompts": "prompt", "skills": "skill"}
# How a message names an element kind.
KIND_LABELS = {
    "prompt": "Prompt",
    "skill": "skill",
    "builtin_tool": "built-in tool group",
    "custom_tool": "custom tool",
    "mcp_server": "MCP server",
    "knowledge_base": "knowledge base",
    "integration": "integration",
    "handover": "handover agent",
}


class ChangeRefusedError(ValueError):
    """A change, or a variant's list of changes, the catalog refuses; the message names it."""


@dataclass(frozen=True)
class Target:
    """A parsed target: its kind (``temperature``, ``prompt``, ``skills``...) and its element.

    The element is a UUID for a row of this instance, a name for a built-in tool
    group or an integration provider.
    """

    kind: str
    element_id: uuid.UUID | str | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.element_id}" if self.element_id else self.kind

    @property
    def instance_bound(self) -> bool:
        """Whether the element is a row of this instance, which another instance does not have."""
        return isinstance(self.element_id, uuid.UUID)


ValueKind = Literal["none", "temperature", "effort", "iterations", "text", "skill_text", "version"]


@dataclass(frozen=True)
class OpSpec:
    """What one (op, target kind) pair takes, and whether LLM Only applies it.

    LLM Only sends the persona and the temperature to the model, nothing else
    (``_execute_agent_llm_only``), so only the ops on those two apply there.
    """

    value: ValueKind
    llm_only: bool = False


CATALOG: dict[tuple[Op, str], OpSpec] = {
    ("set", "temperature"): OpSpec("temperature", llm_only=True),
    ("set", "reasoning_effort"): OpSpec("effort"),
    ("set", "max_iterations"): OpSpec("iterations"),
    ("set", "persona"): OpSpec("text", llm_only=True),
    ("set", "guardrails"): OpSpec("text"),
    ("set", "skill"): OpSpec("skill_text"),
    ("pin", "persona"): OpSpec("version", llm_only=True),
    ("pin", "prompt"): OpSpec("version"),
    ("pin", "skill"): OpSpec("version"),
    ("remove", "persona"): OpSpec("none", llm_only=True),
    ("remove", "prompt"): OpSpec("none"),
    ("remove", "skill"): OpSpec("none"),
    ("remove", "prompts"): OpSpec("none"),
    ("remove", "skills"): OpSpec("none"),
    **{(REMOVE, kind): OpSpec("none") for kind in REMOVED_ELEMENT_KEYS},
}


@dataclass(frozen=True)
class Change:
    """One checked change: its op, its parsed target and its value, normalised."""

    op: Op
    target: Target
    value: object = None

    def as_dict(self) -> dict[str, object]:
        stored: dict[str, object] = {"op": self.op, "target": self.target.key}
        if self.value is not None:
            stored["value"] = self.value
        return stored


def parse_target(raw: str) -> Target:
    if raw in SCALAR_TARGETS:
        return Target(raw)
    kind, sep, element = raw.partition(":")
    if sep and kind in UUID_ELEMENT_KINDS:
        try:
            return Target(kind, uuid.UUID(element))
        except ValueError:
            pass
    if sep and kind in NAMED_ELEMENT_KINDS and _ELEMENT_NAMES[kind].fullmatch(element):
        return Target(kind, element)
    raise ChangeRefusedError(f"Unknown target '{raw}'")


def _value(spec: OpSpec, op: Op, target: Target, value: object) -> object:
    """*value* checked against what the pair takes, normalised for storage."""
    where = f"'{op} {target.key}'"
    if spec.value == "none":
        if value is not None:
            raise ChangeRefusedError(f"{where} takes no value")
        return None
    if value is None:
        raise ChangeRefusedError(f"{where} needs a value")
    if spec.value == "temperature":
        low, high = TEMPERATURE_RANGE
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise ChangeRefusedError(f"{where}: the temperature is a number")
        if not low <= value <= high:
            raise ChangeRefusedError(f"{where}: the temperature is between {low:g} and {high:g}")
        return float(value)
    if spec.value == "effort":
        if value not in EFFORT_LEVELS:
            raise ChangeRefusedError(f"{where}: the reasoning effort is one of {', '.join(EFFORT_LEVELS)}")
        return value
    if spec.value in ("iterations", "version"):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ChangeRefusedError(f"{where}: a whole number is expected")
        ceiling = MAX_ITERATIONS_CEILING if spec.value == "iterations" else None
        if value < 1 or (ceiling is not None and value > ceiling):
            bound = f"between 1 and {ceiling}" if ceiling else "at least 1"
            raise ChangeRefusedError(f"{where}: the number is {bound}")
        return value
    if not isinstance(value, str) or not value.strip():
        raise ChangeRefusedError(f"{where}: a non-empty text is expected")
    if spec.value == "skill_text":
        if len(value.encode()) > SKILL_CONTENT_MAX_BYTES:
            raise ChangeRefusedError(f"{where}: the text is longer than a skill may be")
    elif len(value) > MAX_TEXT_LENGTH:
        raise ChangeRefusedError(f"{where}: the text is longer than {MAX_TEXT_LENGTH} characters")
    return value


def check_change(op: str, target: str, value: object = None, *, llm_only: bool = False) -> Change:
    """One change checked against the catalog, or :class:`ChangeRefusedError` naming it."""
    if op not in OPS:
        raise ChangeRefusedError(f"Unknown operation '{op}'")
    parsed = parse_target(target)
    spec = CATALOG.get((op, parsed.kind))  # type: ignore[arg-type]
    if spec is None:
        raise ChangeRefusedError(f"'{op}' does not apply to '{parsed.key}'")
    if llm_only and not spec.llm_only:
        raise ChangeRefusedError(
            f"'{op} {parsed.key}' does not apply to an LLM Only evaluation, which sends the model "
            "the persona and the temperature only"
        )
    return Change(op, parsed, _value(spec, op, parsed, value))  # type: ignore[arg-type]


def check_changes(raw: list[dict[str, object]], *, llm_only: bool = False) -> list[Change]:
    """A variant's change list checked: each change, and no two that contradict each other.

    Refused: an empty list, two changes on one target, and a group target
    (``prompts``, ``skills``) beside one of its members, whose changes would
    contradict each other.
    """
    if not raw:
        raise ChangeRefusedError("A variant changes at least one thing")
    if len(raw) > MAX_CHANGES_PER_VARIANT:
        raise ChangeRefusedError(f"A variant holds at most {MAX_CHANGES_PER_VARIANT} changes")
    changes = [
        check_change(str(item.get("op")), str(item.get("target")), item.get("value"), llm_only=llm_only) for item in raw
    ]
    seen: set[str] = set()
    for change in changes:
        if change.target.key in seen:
            raise ChangeRefusedError(f"Two changes on '{change.target.key}'")
        seen.add(change.target.key)
    kinds = {change.target.kind for change in changes}
    for group, member in GROUP_MEMBERS.items():
        if group in kinds and member in kinds:
            raise ChangeRefusedError(f"'{group}' and one of its {member}s are changed together")
    return changes


def check_name(raw: str) -> str:
    """A variant's name, trimmed; never empty, never the reference's label."""
    name = raw.strip()
    if not name:
        raise ChangeRefusedError("A variant has a name")
    if name.casefold() == REFERENCE_LABEL.casefold():
        raise ChangeRefusedError(f"'{REFERENCE_LABEL}' names the agent as configured")
    return name
