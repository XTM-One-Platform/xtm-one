"""#5188: the organization context agent tools are named by their domain.

The profile read and write are ``get_organization`` / ``update_organization``;
the inventory writes are ``*_inventory_*``. The former names answer for one
release: a call under them runs the same handler (``ToolDefinition.aliases``),
and an allow or deny list naming them keeps its meaning
(``RENAMED_BUILTIN_FUNCTIONS``).
"""

from __future__ import annotations

from app.services.builtin_tool_aliases import RENAMED_BUILTIN_FUNCTIONS, current_function_name
from app.services.builtin_tools import organization_context as read_mod
from app.services.builtin_tools import organization_context_write as write_mod

_FORMER_TO_CURRENT = {
    "get_organization_context": "get_organization",
    "update_organization_context": "update_organization",
    "upsert_organization_rows": "upsert_inventory_rows",
    "remove_organization_rows": "remove_inventory_rows",
    "run_organization_import": "run_inventory_import",
    "list_organization_syncs": "list_inventory_syncs",
    "create_organization_sync": "create_inventory_sync",
    "update_organization_sync": "update_inventory_sync",
    "run_organization_sync": "run_inventory_sync",
}


def test_former_names_map_to_the_domain_names_in_allow_and_deny_lists() -> None:
    for former, current in _FORMER_TO_CURRENT.items():
        assert RENAMED_BUILTIN_FUNCTIONS[former] == current
        assert current_function_name(former) == current


def test_the_write_module_declares_the_same_renames() -> None:
    assert {k: v for k, v in _FORMER_TO_CURRENT.items() if k != "get_organization_context"} == (
        write_mod.DEPRECATED_TOOL_NAMES
    )
    for former, current in write_mod.DEPRECATED_TOOL_NAMES.items():
        assert former in write_mod.former_names(current)


def test_the_profile_read_answers_under_its_former_name() -> None:
    tools, _executor = read_mod.build_organization_context_tool()
    by_name = {tool.name: tool for tool in tools}
    assert "get_organization_context" not in by_name, "the former name is never offered"
    assert "get_organization_context" in by_name["get_organization"].aliases
