"""The run gates over the REAL registry: every tool of every integration (#6761).

Which tools an agent loses around an autonomous run is a security boundary, so the exact
set is written here, not derived from the policy it checks: a provider that adds, renames
or stops declaring a tool changes this file in the same review.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

import pytest

from app.agents.builtin_agents import BUILTIN_AGENTS
from app.api.v1.integration_catalog import build_dummy_token
from app.services.builtin_tools import (
    is_arsenal_author_agent,
    is_product_write_tool,
    is_run_orchestrator_agent,
    is_tradecraft_writer_agent,
    narrow_orchestrator_arsenal_tools,
    strip_product_write_tools,
    strip_run_scoped_tools,
)
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolDefinition

_ARSENAL = "manage_openaev_threat_arsenal"

_RUN_WRITES = {
    "author_openaev_attack_path_step",
    "consume_openaev_directives",
    "delete_openaev_attack_path_step",
    "ensure_openaev_target_team",
    "evaluate_openaev_attack_path",
    "promote_openaev_finding_to_asset",
    "record_openaev_event",
    "set_openaev_run_scope",
    "update_openaev_attack_path_step",
    "update_openaev_run_status",
}

_PRODUCT_WRITES = {
    f"manage_openaev_{name}"
    for name in (
        "article",
        "asset",
        "asset_group",
        "atomic_testing",
        "attack_pattern",
        "challenge",
        "channel",
        "connector_instance",
        "dashboard",
        "document",
        "expectation",
        "finding",
        "group",
        "inject",
        "kill_chain_phase",
        "lessons",
        "notification",
        "organization",
        "payload",
        "phishing",
        "player",
        "profile",
        "reporting",
        "role",
        "scenario",
        "security_platform",
        "settings",
        "simulation",
        "tag",
        "team",
        "user",
        "variable",
        "vulnerability",
    )
}

_READS = [
    "list",
    "list_non_tabletop",
    "get",
    "usages",
    "domain_counts",
    "author_counts",
    "facet_counts",
    "argument_types",
    "security_platforms",
    "schemas",
]


@functools.cache
def _every_tool() -> tuple[ToolDefinition, ...]:
    builders: dict[str, Any] = PROVIDER_TOOLS
    return tuple(
        tool
        for provider, build in builders.items()
        for tool in build(build_dummy_token(provider), CallableToolExecutor(), refresh_fn=lambda: None)
    )


def _removed(kept: list[ToolDefinition]) -> set[str]:
    return {tool.name for tool in _every_tool()} - {tool.name for tool in kept}


def _changed(kept: list[ToolDefinition]) -> dict[str, ToolDefinition]:
    before = {tool.name: tool for tool in _every_tool()}
    return {tool.name: tool for tool in kept if tool is not before[tool.name]}


def _actions(tool: ToolDefinition) -> list[str]:
    return list(tool.input_schema["properties"]["action"]["enum"])


def test_the_registry_is_the_real_one() -> None:
    assert len(_every_tool()) > 4000


@pytest.mark.parametrize("suffix", ["", "__acme"])
def test_what_counts_as_a_write_of_a_product_with_runs(suffix: str) -> None:
    writes = {tool.name for tool in _every_tool() if is_product_write_tool(tool.name + suffix)}
    assert writes == _PRODUCT_WRITES | _RUN_WRITES | {_ARSENAL}


@pytest.mark.parametrize(
    ("allow_arsenal", "added"),
    [(True, {"create", "update"}), (False, set())],
    ids=["delegated", "consulted"],
)
def test_an_advisory_agent_loses_every_write_but_the_arsenal(allow_arsenal: bool, added: set[str]) -> None:
    kept = strip_product_write_tools(list(_every_tool()), allow_arsenal=allow_arsenal)
    assert _removed(kept) == _PRODUCT_WRITES | _RUN_WRITES
    changed = _changed(kept)
    assert set(changed) == {_ARSENAL}
    assert [action for action in _actions(changed[_ARSENAL]) if action not in added] == _READS
    assert added <= set(_actions(changed[_ARSENAL]))
    original = next(tool for tool in _every_tool() if tool.name == _ARSENAL)
    # Only a consulted agent is told to advise in place of the tool's own description.
    assert (changed[_ARSENAL].description == original.description) is allow_arsenal
    assert changed[_ARSENAL].description.startswith("Read-only on a consult:") is not allow_arsenal


def test_a_turn_outside_a_run_loses_the_tools_of_a_run() -> None:
    kept = strip_run_scoped_tools(list(_every_tool()))
    assert _removed(kept) == _RUN_WRITES | {"get_openaev_run_scope", "read_openaev_attack_path_state"}
    assert _changed(kept) == {}


def test_the_orchestrator_loses_bulk_delete_alone() -> None:
    kept = narrow_orchestrator_arsenal_tools(list(_every_tool()))
    assert _removed(kept) == set()
    changed = _changed(kept)
    assert set(changed) == {_ARSENAL}
    original = next(tool for tool in _every_tool() if tool.name == _ARSENAL)
    assert set(_actions(original)) - set(_actions(changed[_ARSENAL])) == {"bulk_delete"}
    assert changed[_ARSENAL].description.startswith("Read AND author the OpenAEV Threat Arsenal.")


@pytest.mark.parametrize(
    ("holds", "slugs"),
    [
        (is_arsenal_author_agent, ["openaev-payload-creator"]),
        (is_run_orchestrator_agent, ["openaev-attack-path-orchestrator"]),
        (is_tradecraft_writer_agent, ["openaev-attack-path-orchestrator"]),
    ],
)
def test_the_part_of_each_agent_is_its_seeds_alone(holds: Callable[..., bool], slugs: list[str]) -> None:
    every = [agent["slug"] for agent in BUILTIN_AGENTS]
    assert [slug for slug in every if holds(slug, is_builtin=True)] == slugs
    # A person's own agent under the same slug holds no part.
    assert not [slug for slug in every if holds(slug, is_builtin=False)]
    assert not holds(None, is_builtin=True)
    assert not holds("", is_builtin=True)
