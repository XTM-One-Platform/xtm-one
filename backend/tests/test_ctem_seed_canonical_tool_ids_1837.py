"""Seeded agents are stored under current built-in group ids only (#1837, #5257).

A definition composes its selection with ``builtin_tool_wiring.seed_selection``
(groups and sub-suites in, current group ids out); the seed refuses any other id.
"""

import pytest
from app.agents.builtin_agents import BUILTIN_AGENTS
from app.agents.seed import _sync_agent_fields
from app.models.agent import Agent
from app.services.builtin_allowed_tools import (BuiltinToolIdsError,
                                                builtin_group_ids)
from app.services.builtin_tool_wiring import seed_selection


def _seeded(data: dict) -> Agent:
    agent = Agent(slug=data["slug"], name=data["name"])
    _sync_agent_fields(agent, data)
    return agent


def test_sub_suites_are_stored_as_their_group_scoped_to_what_they_wire() -> None:
    data = {
        "slug": "ctem-threat-relevance-analyst",
        "name": "X",
        **seed_selection(sub_suites=("shared_state", "work_items", "web_fetch")),
    }
    agent = _seeded(data)
    assert agent.builtin_tool_ids == ["coordination", "web"]
    assert set(agent.builtin_allowed_tools) == {"coordination", "web"}
    assert "workset_add_item" not in agent.builtin_allowed_tools["coordination"]
    assert "browser" not in agent.builtin_allowed_tools["web"]


@pytest.mark.parametrize("data", BUILTIN_AGENTS, ids=lambda d: d["slug"])
def test_every_seeded_agent_names_current_group_ids_only(data: dict) -> None:
    agent = _seeded(data)
    assert set(agent.builtin_tool_ids or []) <= set(builtin_group_ids()), data["slug"]
    assert set(agent.builtin_allowed_tools or {}) <= set(builtin_group_ids()), data["slug"]


def test_a_definition_naming_a_former_id_fails_the_seed() -> None:
    with pytest.raises(BuiltinToolIdsError, match="work_items"):
        _seeded({"slug": "x", "name": "X", "builtin_tool_ids": ["work_items"]})


def test_a_group_definition_is_left_unscoped() -> None:
    agent = _seeded({"slug": "ctem-risk-quantifier", "name": "Y", "builtin_tool_ids": ["coordination"]})
    assert agent.builtin_tool_ids == ["coordination"]
    assert agent.builtin_allowed_tools is None
