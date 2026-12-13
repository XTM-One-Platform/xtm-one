"""#5188 then #5251 S7: the organization agent tools are named by their domain, and only so.

The profile read and write are ``get_organization`` / ``update_organization``;
the inventory writes are ``*_inventory_*``. The #5188 former names are gone
with no alias (#5251 S7, Sam: no deprecated name): no definition answers them,
no allow or deny list maps them, and migration ``r5251toolnames01`` rewrites
the stored lists that named them.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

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
_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/r5251toolnames01_drop_former_organization_tool_names.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location("r5251toolnames01", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("former", sorted(_FORMER_TO_CURRENT))
def test_a_former_name_is_no_longer_mapped(former: str) -> None:
    assert former not in RENAMED_BUILTIN_FUNCTIONS
    assert current_function_name(former) == former


def test_no_definition_answers_a_former_name() -> None:
    read_defs, _ = read_mod.build_organization_context_tool()
    write_defs, _ = write_mod.build_organization_context_write_tools(user_id=None, caller_is_admin=False)
    inv_defs, _ = write_mod.build_inventory_write_tools(user_id=None, caller_is_admin=False)
    answered = {name for d in (*read_defs, *write_defs, *inv_defs) for name in (d.name, *d.aliases)}
    assert not answered & set(_FORMER_TO_CURRENT)
    assert "get_organization" in answered


def test_the_migration_renames_exactly_the_former_names() -> None:
    assert _migration().FORMER_NAMES == _FORMER_TO_CURRENT


def test_the_migration_rewrites_a_list_in_order_without_a_duplicate() -> None:
    module = _migration()
    assert module.renamed(["web_fetch", "run_organization_sync", "run_inventory_sync", "get_organization_context"]) == [
        "web_fetch",
        "run_inventory_sync",
        "get_organization",
    ]
    assert module.renamed(None) is None
    assert module.renamed_map({"inventory": ["upsert_organization_rows"], "web": None}) == {
        "inventory": ["upsert_inventory_rows"],
        "web": None,
    }
    once = module.renamed_map({"inventory": ["list_organization_syncs", "list_inventory_syncs"]})
    assert module.renamed_map(once) == once == {"inventory": ["list_inventory_syncs"]}
