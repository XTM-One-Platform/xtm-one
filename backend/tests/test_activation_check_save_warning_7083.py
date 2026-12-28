"""A gate check on a tool that answers plain text is saved with a warning (#7083)."""

from __future__ import annotations

import pytest

from app.api.v1.integration_catalog import build_dummy_token
from app.services.assignment_activation_check import text_only_tools, text_only_warning
from app.services.builtin_tool_catalog import build_builtin_tool_catalog
from app.services.integration_tools import PROVIDER_TOOLS
from app.services.tool_effects_index import known_to_answer_data, known_tool_type
from app.tools.base import CallableToolExecutor


@pytest.mark.parametrize(
    "tool",
    [
        "query_loki_logs",
        "search_jira_issues",
        "count_jira_issues",
        "query_notion_database",
        "list_microsoft_calendar_events",
        "list_work_items",
        "get_shared_state",
        "search_jira_issues__corp",
    ],
)
def test_a_tool_that_answers_data_is_saved_without_a_warning(tool: str) -> None:
    assert known_to_answer_data(tool) is True
    assert text_only_warning({"tool": tool}) is None


@pytest.mark.parametrize("tool", ["list_agents", "web_fetch", "get_jira_issue", "get_jira_issue__corp"])
def test_a_tool_that_answers_text_is_named(tool: str) -> None:
    assert known_to_answer_data(tool) is False
    warning = text_only_warning({"tool": tool})
    assert warning is not None
    assert tool in warning
    assert "every run starts" in warning


def test_a_tool_nothing_is_known_of_is_not_warned_about() -> None:
    assert known_to_answer_data("some_mcp_server_tool") is None
    assert text_only_tools({"tool": "some_mcp_server_tool"}) == []


@pytest.mark.parametrize("key", ["also", "or"])
def test_every_listed_check_is_read_and_a_tool_named_once(key: str) -> None:
    check = {"tool": "list_work_items", key: [{"tool": "list_agents"}, {"tool": "list_agents"}, {"tool": "web_fetch"}]}
    assert text_only_tools(check) == ["list_agents", "web_fetch"]


@pytest.mark.parametrize(
    "check",
    [
        {"tool": "list_work_items", "also": [{"tool": "list_agents"}]},
        {"tool": "list_agents", "also": [{"tool": "list_work_items"}]},
        {"tool": "list_agents", "also": [{"tool": "some_mcp_server_tool"}]},
    ],
)
def test_a_mixed_also_chain_says_the_other_checks_decide(check: dict[str, object]) -> None:
    """The text-only check is passed over, and another one can still skip the run."""
    warning = text_only_warning(check)
    assert warning is not None
    assert "calls list_agents, not declared" in warning
    assert "only the other checks decide whether a run starts" in warning
    assert "every run starts" not in warning


@pytest.mark.parametrize(
    "check",
    [
        {"tool": "list_agents", "also": [{"tool": "web_fetch"}]},
        {"tool": "list_agents", "or": [{"tool": "web_fetch"}]},
        {"tool": "list_work_items", "or": [{"tool": "list_agents"}]},
    ],
)
def test_a_chain_that_can_never_skip_a_run_says_every_run_starts(check: dict[str, object]) -> None:
    warning = text_only_warning(check)
    assert warning is not None
    assert "every run starts" in warning
    assert "other checks" not in warning


@pytest.mark.parametrize("check", [None, {}, "x"])
def test_no_check_no_warning(check: object) -> None:
    assert text_only_tools(check) == []
    assert text_only_warning(check) is None


def test_only_a_read_declares_that_it_answers_data() -> None:
    """A check takes a read-only tool: the declaration on any other says nothing."""
    catalog = build_builtin_tool_catalog(include_disabled=True)
    declared = {d["name"] for definitions in catalog.values() for d in definitions if d.get("answers_data")}
    for provider, builder in PROVIDER_TOOLS.items():
        definitions = builder(build_dummy_token(provider), CallableToolExecutor(), refresh_fn=lambda: None)
        declared |= {d.name for d in definitions if d.answers_data}
    assert declared
    assert sorted(name for name in declared if known_tool_type(name) != "read") == []
