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

"""The one way an evaluated turn reads what a run changes in the agent.

``evaluation_overrides`` carries what a run's version snapshot or its placebo arm
sets in place of the agent's current configuration (``resolve_run_snapshot_overrides``,
``control_arm_overrides``, a Platform Health sandbox run), and what its variant removes
from it (``variant_overrides``). Every reader goes through
:class:`EvaluationOverrides`, which is empty outside evaluation mode, so no key can
reach a chat turn or an assignment (``tests/test_evaluation_overrides_accessor.py``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from app.models.agent_config_version import TRACKED_AGENT_CONFIG_FIELDS

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.agent import Agent
    from app.services.fleet_runs import FleetRunDefaults

# The element kinds a variant removes, and the key listing the removed ones
# (dev-docs/evaluation-variants.md, 6.3). Each key is read where the turn
# assembles that kind, before the tool list and the prompt name it.
REMOVED_ELEMENT_KEYS: Mapping[str, str] = MappingProxyType(
    {
        "builtin_tool": "removed_builtin_tool_ids",
        "custom_tool": "removed_custom_tool_ids",
        "mcp_server": "removed_mcp_server_ids",
        "knowledge_base": "removed_knowledge_base_ids",
        "integration": "removed_integration_providers",
        "handover": "removed_handover_agent_ids",
    }
)

# Every key a run may set. A tracked config field is replayed from its version, so
# each one is a key; the rest are the texts and skill choices a snapshot or a control
# arm puts in place of the agent's, and the elements a variant removes.
OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        *TRACKED_AGENT_CONFIG_FIELDS,
        "persona",
        "prompt_fragment",
        "skill_versions",
        "skill_ids_removed",
        "skill_substitutes",
        *REMOVED_ELEMENT_KEYS.values(),
    }
)


class EvaluationOverrides:
    """A run's overrides, read key by key; empty outside evaluation mode.

    ``has`` tells a key set to ``None`` (the field was unset when the run was
    created: the turn takes the default path) from a key not set (the agent's
    current value). A key outside :data:`OVERRIDE_KEYS` is a programming error.
    A stored key outside the catalog is ignored, as it always was.
    """

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, object] | None = None) -> None:
        self._values: dict[str, object] = {key: value for key, value in (values or {}).items() if key in OVERRIDE_KEYS}

    @classmethod
    def of(cls, raw: object, *, evaluation_mode: bool) -> EvaluationOverrides:
        if not evaluation_mode or not isinstance(raw, Mapping):
            return EMPTY_OVERRIDES
        return cls(raw)

    def has(self, key: str) -> bool:
        return _known(key) in self._values

    def get(self, key: str) -> object | None:
        return self._values.get(_known(key))

    def __repr__(self) -> str:
        return f"EvaluationOverrides({sorted(self._values)})"


def _known(key: str) -> str:
    if key not in OVERRIDE_KEYS:
        raise KeyError(f"{key!r} is not an evaluation override")
    return key


EMPTY_OVERRIDES = EvaluationOverrides()


def removed_ids(value: object) -> frozenset[str]:
    """A ``removed_*`` override's value as text ids; empty when unset."""
    return frozenset(str(item) for item in value) if isinstance(value, list | tuple | set | frozenset) else frozenset()


def without[T](ids: Iterable[T] | None, removed: object) -> list[T]:
    """*ids* without those *removed* (a ``removed_*`` override's value) lists, compared as text; order kept."""
    dropped = removed_ids(removed)
    return [item for item in ids or () if str(item) not in dropped]


def configured_turn_max_iterations(
    agent_max_iterations: int | None,
    fleet: FleetRunDefaults | None,
    platform_max_iterations: int,
    overrides: EvaluationOverrides = EMPTY_OVERRIDES,
) -> int:
    """A turn's iteration cap before the chat floor: the agent's, else its home
    fleet's, else the platform's.

    A replayed ``max_iterations`` stands in for the agent's own cap; one that is no
    ``int`` (``None``: unset when the run was created, or ``True``) leaves the agent
    without one, so the fleet's or the platform's applies. The one resolution
    ``run_agent_chat`` and the reuse fingerprint share.
    """
    from app.models.general_assistant_config import configured_max_iterations
    from app.services.fleet_runs import member_max_iterations

    own = agent_max_iterations
    if overrides.has("max_iterations"):
        replayed = overrides.get("max_iterations")
        own = replayed if isinstance(replayed, int) and not isinstance(replayed, bool) else None
    return configured_max_iterations(member_max_iterations(own, fleet), platform_max_iterations)


async def agent_turn_max_iterations(
    db: AsyncSession, agent: Agent, overrides: EvaluationOverrides = EMPTY_OVERRIDES
) -> int:
    """:func:`configured_turn_max_iterations` for *agent*, its home fleet and the
    platform's stored cap read from the database: the cap before the chat floor."""
    from sqlalchemy import select

    from app.models.general_assistant_config import DEFAULT_MAX_ITERATIONS, GeneralAssistantConfig
    from app.services.fleet_runs import fleet_run_defaults

    stored = await db.scalar(select(GeneralAssistantConfig.max_iterations).limit(1))
    platform_max_iterations = stored if stored is not None else DEFAULT_MAX_ITERATIONS
    return configured_turn_max_iterations(
        agent.max_iterations, await fleet_run_defaults(db, agent), platform_max_iterations, overrides
    )


async def turn_reasoning_effort(
    db: AsyncSession,
    agent: Agent,
    overrides: EvaluationOverrides = EMPTY_OVERRIDES,
    call_override: str | None = None,
) -> str | None:
    """A turn's reasoning effort: a replayed value, else the caller's pin
    (*call_override*, a flow's agent node), else the agent's own, else the
    platform default. A replayed blank stands for "unset when the run was
    created": the platform default, not the agent's current value. The one
    resolution ``run_agent_chat`` and the run state share."""
    if overrides.has("reasoning_effort"):
        replayed = overrides.get("reasoning_effort")
        if isinstance(replayed, str) and replayed.strip():
            return replayed
    elif call_override and call_override.strip():
        return call_override
    elif agent.reasoning_effort:
        return str(agent.reasoning_effort)
    from app.api.v1.platform_settings_helpers import get_platform_settings

    return (await get_platform_settings(db)).default_reasoning_effort
