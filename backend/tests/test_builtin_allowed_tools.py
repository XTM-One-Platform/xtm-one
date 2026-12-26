"""Per-function scoping of built-in tool groups: ``builtin_allowed_tools``.

Same semantics as ``mcp_allowed_tools``: a group absent or mapped to null keeps
every function, a list keeps only the functions it names. The filter is keyed
on the definition's ``source`` (``builtin:<group id>``), never removes a
``core`` tool, and leaves every non-built-in tool alone.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import pytest

from app.models.agent_copy import (
    AGENT_BUNDLE_PORTABLE_FIELDS,
    AGENT_COPY_FIELDS,
    ASSIGNMENT_COPY_FIELDS,
)
from app.services import builtin_allowed_tools as bat
from app.services.builtin_tools import (
    apply_tool_deny_list,
    filter_builtin_tools,
    merge_tool_allow_lists,
)


@dataclass
class _Def:
    name: str
    source: str
    core: bool = False


def _tools() -> list[_Def]:
    return [
        # The platform group's source: lists are keyed by the group id (#5257).
        _Def("list_agents", "builtin:platform"),
        _Def("get_agent", "builtin:platform"),
        _Def("delete_agent", "builtin:platform"),
        _Def("web_fetch", "builtin:web"),
        _Def("schedule_work_item", "builtin:coordination", core=True),
        _Def("search_github_issues", "integration:github"),
        _Def("custom_tool", "custom:1234"),
    ]


def _names(defs) -> list[str]:
    return [d.name for d in defs]


def test_no_map_keeps_everything():
    tools = _tools()
    assert filter_builtin_tools(tools, None) is tools
    assert filter_builtin_tools(tools, {}) is tools


def test_list_keeps_only_named_functions_of_that_group():
    kept = filter_builtin_tools(_tools(), {"platform": ["list_agents", "get_agent"]})
    assert _names(kept) == [
        "list_agents",
        "get_agent",
        "web_fetch",
        "schedule_work_item",
        "search_github_issues",
        "custom_tool",
    ]


def test_null_group_keeps_every_function():
    kept = filter_builtin_tools(_tools(), {"platform": None})
    assert "delete_agent" in _names(kept)


def test_empty_list_removes_the_group_but_not_core_tools():
    kept = filter_builtin_tools(_tools(), {"platform": [], "coordination": []})
    assert "list_agents" not in _names(kept)
    assert "schedule_work_item" in _names(kept)


def test_non_builtin_sources_are_untouched():
    kept = filter_builtin_tools(_tools(), {"github": [], "1234": []})
    assert "search_github_issues" in _names(kept)
    assert "custom_tool" in _names(kept)


def test_deny_list_still_applies_after_the_allow_list():
    allowed = filter_builtin_tools(_tools(), {"platform": ["list_agents", "delete_agent"]})
    kept = apply_tool_deny_list(allowed, ["delete_agent"])
    assert "delete_agent" not in _names(kept)
    assert "list_agents" in _names(kept)


def test_agent_and_assignment_lists_intersect():
    merged = merge_tool_allow_lists(
        {"platform": ["list_agents", "get_agent"]},
        {"platform": ["get_agent", "delete_agent"]},
    )
    assert _names(filter_builtin_tools(_tools(), merged))[:1] == ["get_agent"]
    assert "list_agents" not in _names(filter_builtin_tools(_tools(), merged))


def test_normalize_drops_null_groups_and_dedupes(monkeypatch):
    monkeypatch.setattr(bat, "builtin_group_functions", lambda g: ("a", "b") if g == "grp" else ())
    assert bat.normalize_builtin_allowed_tools(None) is None
    assert bat.normalize_builtin_allowed_tools({}) is None
    assert bat.normalize_builtin_allowed_tools({"grp": None}) is None
    assert bat.normalize_builtin_allowed_tools({"grp": ["b", "a", "b"]}) == {"grp": ["b", "a"]}
    assert bat.normalize_builtin_allowed_tools({"grp": []}) == {"grp": []}


def test_normalize_names_the_valid_functions(monkeypatch):
    monkeypatch.setattr(bat, "builtin_group_functions", lambda g: ("a", "b") if g == "grp" else ())
    with pytest.raises(bat.BuiltinAllowedToolsError) as exc:
        bat.normalize_builtin_allowed_tools({"grp": ["a", "zz"]})
    assert "zz" in str(exc.value) and "Valid functions: a, b" in str(exc.value)
    with pytest.raises(bat.BuiltinAllowedToolsError, match="unknown built-in group 'nope'"):
        bat.normalize_builtin_allowed_tools({"nope": ["a"]})
    with pytest.raises(bat.BuiltinAllowedToolsError):
        bat.normalize_builtin_allowed_tools({"grp": "a"})
    with pytest.raises(bat.BuiltinAllowedToolsError):
        bat.normalize_builtin_allowed_tools(["grp"])


# #6120: on a Copilot-mode deployment the inventory reads build nothing, so the
# deployment's inventory list omits them; an agent whose stored list names them
# (migration t5222tiles01) could save no change to its tools any more.
_COPILOT_INVENTORY = ("get_inventory_summary", "list_exposure_findings")
_PLATFORM = ("list_agents", "request_integration_sign_in", "cancel_integration_sign_in")


def _copilot_groups(group: str) -> tuple[str, ...]:
    return {"inventory": _COPILOT_INVENTORY, "platform": _PLATFORM}.get(group, ())


def test_adding_to_one_group_passes_with_stale_reads_stored_in_another(monkeypatch):
    from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS

    monkeypatch.setattr(bat, "builtin_group_functions", _copilot_groups)
    stored = {"inventory": list(INVENTORY_QUERY_TOOLS), "platform": ["list_agents"]}
    written = {**stored, "platform": list(_PLATFORM)}
    assert bat.normalize_builtin_allowed_tools(written, stored) == written
    # Hidden by the mode, never unknown: the reads pass on a first write too.
    assert bat.normalize_builtin_allowed_tools(written) == written


def test_a_name_already_stored_passes_while_a_new_unknown_name_is_refused(monkeypatch):
    monkeypatch.setattr(bat, "builtin_group_functions", _copilot_groups)
    stored = {"platform": ["list_agents", "retired_function"]}
    kept = {"platform": ["list_agents", "retired_function", "request_integration_sign_in"]}
    assert bat.normalize_builtin_allowed_tools(kept, stored) == kept
    with pytest.raises(bat.BuiltinAllowedToolsError) as exc:
        bat.normalize_builtin_allowed_tools({"platform": ["list_agents", "typo_function"]}, stored)
    assert "typo_function" in str(exc.value) and "retired_function" not in str(exc.value)
    assert "Valid functions: list_agents" in str(exc.value)


def test_known_functions_add_the_inventory_reads_the_mode_hides(monkeypatch):
    from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS

    monkeypatch.setattr(bat, "builtin_group_functions", _copilot_groups)
    known = bat.builtin_group_known_functions("inventory")
    assert set(INVENTORY_QUERY_TOOLS) <= set(known)
    assert known[: len(_COPILOT_INVENTORY)] == _COPILOT_INVENTORY
    assert bat.builtin_group_known_functions("platform") == _PLATFORM
    assert bat.builtin_group_known_functions("nope") == ()


# #6784: the code interpreter builds its workspace tools only for a turn or a run
# that has a workspace, so the catalog, built without one, lists none of them.


def _code_interpreter_group(monkeypatch):
    """Every definition the group builds for a turn with a workspace, the command tools included."""
    from app.core.config import settings
    from app.services.builtin_tools.media import build_code_interpreter_tool

    monkeypatch.setattr(settings, "code_interpreter_workspace_enabled", True)
    monkeypatch.setattr(settings, "disable_code_interpreter", False)
    monkeypatch.setattr(settings, "custom_tool_sandbox", "opensandbox")
    definitions, _ = build_code_interpreter_tool(user_id=str(uuid.uuid4()), conversation_id=str(uuid.uuid4()))
    return definitions


def test_a_workspace_tool_is_accepted_in_an_allow_list():
    from app.services.builtin_tools.sandbox_workspace import SANDBOX_TOOL_NAMES

    scope = {"code_interpreter": ["sandbox_grep"]}
    assert bat.normalize_builtin_allowed_tools(scope) == scope
    every = {"code_interpreter": list(SANDBOX_TOOL_NAMES)}
    assert bat.normalize_builtin_allowed_tools(every) == every


def test_a_misspelt_workspace_tool_is_refused_with_the_workspace_tools_named():
    with pytest.raises(bat.BuiltinAllowedToolsError) as exc:
        bat.normalize_builtin_allowed_tools({"code_interpreter": ["sandbox_grpe"]})
    refused, valid = str(exc.value).split("Valid functions: ")
    assert "unknown function(s) sandbox_grpe" in refused
    assert {"code_interpreter", "sandbox_grep", "materialize_repository"} <= set(valid.split(", "))


def test_a_group_scoped_to_one_workspace_tool_offers_that_tool_alone(monkeypatch):
    definitions = _code_interpreter_group(monkeypatch)
    kept = filter_builtin_tools(definitions, {"code_interpreter": ["sandbox_grep"]})
    assert _names(apply_tool_deny_list(kept, ["code_interpreter"])) == ["sandbox_grep"]


def test_every_function_the_code_interpreter_builds_with_a_workspace_is_known(monkeypatch):
    built = _names(_code_interpreter_group(monkeypatch))
    # Everything is built here, so a name declared for a tool that is gone fails too.
    assert sorted(built) == sorted(bat.builtin_group_known_functions("code_interpreter"))


def test_the_workspace_tools_stay_out_of_what_the_catalog_grants(monkeypatch):
    """The release notice, the approval lists and the pickers read the catalog: none gains a tool."""
    from app.services.builtin_tool_groups import builtin_tool_groups_payload
    from app.services.builtin_tool_release_notice import _catalog

    assert bat.builtin_group_functions("code_interpreter") == ("code_interpreter",)
    assert _catalog()["code_interpreter"] == ["code_interpreter"]
    assert bat.builtin_functions_outside_allowlist({"code_interpreter": ["code_interpreter"]}) == {}
    assert all("conditional_functions" not in entry for entry in builtin_tool_groups_payload({}))
    # A list stored before keeps what it kept, a null group keeps everything.
    definitions = _code_interpreter_group(monkeypatch)
    assert _names(filter_builtin_tools(definitions, {"code_interpreter": ["code_interpreter"]})) == ["code_interpreter"]
    assert filter_builtin_tools(definitions, {"code_interpreter": None}) == definitions


def test_the_field_travels_with_copies_and_bundles():
    assert "builtin_allowed_tools" in AGENT_COPY_FIELDS
    assert "builtin_allowed_tools" in AGENT_BUNDLE_PORTABLE_FIELDS
    assert "builtin_allowed_tools" in ASSIGNMENT_COPY_FIELDS
