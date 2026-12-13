"""#5257: migration u5257bltnids01 rewrites every stored former built-in id and function name.

The row functions of the migration are pure: each store's rewrite is checked
here, then run a second time to prove the migration idempotent. The old
migrations that folded former ids read the frozen ``app.core.migration_builtin_fold``,
never a runtime module, and the runtime never imports it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from app.services.builtin_allowed_tools import builtin_group_ids

BACKEND = Path(__file__).resolve().parents[1]
VERSIONS = BACKEND / "alembic" / "versions"


def _migration() -> ModuleType:
    path = VERSIONS / "u5257bltnids01_rewrite_former_builtin_ids.py"
    spec = importlib.util.spec_from_file_location("u5257bltnids01", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_an_agent_with_former_ids_and_names_is_rewritten_once() -> None:
    migration = _migration()
    stored = (
        ["work_items", "shared_state", "web_fetch", "ctem_read", "concierge_orchestrator", "files"],
        {"work_items": ["list_work_items"], "computer_use": ["read_file", "write_file"]},
        ["list_dir", "get_concierge_cycle"],
        {"x": 1},
    )
    ids, allowed, deny, config = migration.agent_selection(*stored)
    assert set(ids) <= set(builtin_group_ids())
    assert {"coordination", "web", "ctem", "files"} <= set(ids)
    assert "list_work_items" in allowed["coordination"]
    assert allowed["computer_use"] == ["runner_read_file", "runner_write_file"]
    assert deny == ["runner_list_dir", "get_health_cycle"]
    assert config["x"] == 1
    # Idempotent: a current row is left as it is.
    assert migration.agent_selection(ids, allowed, deny, config) == (ids, allowed, deny, config)


def test_a_group_the_fold_scopes_is_marked_platform_written() -> None:
    migration = _migration()
    ids, allowed, _deny, config = migration.agent_selection(["fleets"], None, None, None)
    assert ids == ["platform"]
    assert allowed and allowed.get("platform")
    assert config == {migration.IMPLICIT_SCOPE_CONFIG_KEY: ["platform"]}


def test_an_assignment_allow_list_keyed_by_a_former_id_moves_under_its_group() -> None:
    migration = _migration()
    allowed = migration.assignment_allowed({"shared_state": ["get_shared_state"], "computer_use": ["list_dir"]})
    assert set(allowed) == {"coordination", "computer_use"}
    assert allowed["computer_use"] == ["runner_list_dir"]
    # A list keyed by a former id restricted that id alone: the group keeps the other ids' functions.
    assert "get_shared_state" in allowed["coordination"] and "set_shared_state" not in allowed["coordination"]
    assert "create_work_item" in allowed["coordination"]
    assert migration.assignment_allowed(allowed) == allowed


@pytest.mark.parametrize(
    ("stored", "current"),
    [
        (["web_fetch", "agent_builder", "fleets", "generate_file", "generate_image"], ["web", "platform", "files"]),
        (["template_search", "code_interpreter"], ["design", "code_interpreter"]),
        (["files", "web"], ["files", "web"]),
    ],
)
def test_a_general_assistant_id_list_becomes_group_ids(stored: list[str], current: list[str]) -> None:
    migration = _migration()
    assert migration._current_ids(stored) == current
    assert migration._current_ids(current) == current


def test_a_saved_chat_tool_selection_is_rewritten() -> None:
    migration = _migration()
    payload = {"builtin_tool_ids": ["web_fetch", "browser", "files"], "default_tool_ids": ["work_items"], "k": 1}
    new = migration.saved_tool_selection(payload)
    assert new == {"builtin_tool_ids": ["web", "files"], "default_tool_ids": ["coordination"], "k": 1}
    assert migration.saved_tool_selection(new) == new


def test_a_flow_tool_node_value_is_rewritten() -> None:
    migration = _migration()
    graph = {"nodes": [{"data": {"tools": ["builtin:web_fetch", "builtin:web", "mcp:x", "builtin:ctem_repair"]}}]}
    new = migration.flow_graph(graph)
    assert new == {"nodes": [{"data": {"tools": ["builtin:web", "mcp:x", "builtin:ctem"]}}]}
    assert migration.flow_graph(new) == new


def test_the_downgrade_is_a_documented_no_op() -> None:
    migration = _migration()
    assert migration.downgrade() is None
    assert "No-op" in (migration.downgrade.__doc__ or "")


def test_no_migration_imports_the_removed_runtime_fold() -> None:
    for path in VERSIONS.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for symbol in ("canonical_builtin_selection", "BUILTIN_GROUP_ALIASES", "runtime_builtin_tool_ids"):
            assert f"builtin_tool_aliases import {symbol}" not in text, path.name
        assert "from app.services.builtin_tool_aliases import (" not in text or "organization" in text, path.name


def test_the_runtime_never_imports_the_frozen_fold() -> None:
    app = BACKEND / "app"
    readers = [
        path.relative_to(BACKEND)
        for path in app.rglob("*.py")
        if "migration_builtin_fold" in path.read_text(encoding="utf-8") and path.name != "migration_builtin_fold.py"
    ]
    assert readers == []
