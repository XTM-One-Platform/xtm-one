"""#5188 slice 4: the inventory writes are their own built-in group, and the
inventory and CTEM categories leave the organization context selections."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.services.builtin_tool_catalog import build_builtin_tool_catalog
from app.services.builtin_tool_groups import BUILTIN_TOOL_GROUPS
from app.services.builtin_tools import organization_write as write_mod
from app.services.organization import categories as cats

_MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic/versions/o5188orgcats01_drop_inventory_ctem_org_categories.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location("o5188orgcats01", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_inventory_tile_holds_the_inventory_writes_and_no_profile_function() -> None:
    # #5222: the inventory tile carries the writes next to the reads; the profile group is retired.
    catalog = build_builtin_tool_catalog(include_disabled=True)
    inventory = {d["name"] for d in catalog["inventory"]}
    assert set(write_mod.INVENTORY_WRITE_TOOL_NAMES) <= inventory
    assert "update_organization" not in inventory
    assert "organization_context" not in catalog


def test_the_inventory_writes_are_stamped_and_the_tile_bound_by_anyone() -> None:
    defs, executor = write_mod.build_inventory_write_tools(user_id=None, caller_is_admin=False)
    assert {d.source for d in defs} == {"builtin:inventory"}
    assert executor.handler("update_organization") is None
    assert executor.handler("upsert_inventory_rows") is not None
    group = next(g for g in BUILTIN_TOOL_GROUPS if g.id == "inventory")
    assert group.agent_keyed and not group.bind_admin_only
    assert "inventory" not in write_mod.ADMIN_BOUND_BUILTIN_TOOL_IDS
    assert write_mod.refused_admin_bound_ids(["inventory"], caller_is_admin=False) == []


def test_the_inventory_write_predicate_still_answers_for_an_administrator() -> None:
    assert write_mod.offers_inventory_write(["inventory"], acting_user_id="u", acting_is_admin=True)
    assert not write_mod.offers_inventory_write(["inventory"], acting_user_id="u", acting_is_admin=False)


def test_neither_group_answers_a_former_name() -> None:
    # #5251 S7: the #5188 former names are gone with no alias.
    defs, _ = write_mod.build_organization_context_write_tools(user_id=None, caller_is_admin=False)
    inv_defs, _ = write_mod.build_inventory_write_tools(user_id=None, caller_is_admin=False)
    aliases = {alias for d in (*defs, *inv_defs) for alias in d.aliases}
    assert not aliases & {"update_organization_context", "upsert_organization_rows"}


@pytest.mark.parametrize("name", sorted(cats.DOMAIN_CATEGORIES))
def test_a_selection_naming_a_moved_category_is_refused_and_a_stored_one_dropped(name: str) -> None:
    with pytest.raises(ValueError, match="moved to the inventory and CTEM tools"):
        cats.check_categories([name])
    assert cats.normalize_categories([name, "pirs"]) == ["pirs"]
    assert name not in cats.available_names()


def test_no_category_index_lists_a_moved_category() -> None:
    # #5331: the index get_organization(category="*") answers never names an inventory or CTEM category.
    text = cats.render_categories({name: 3 for name in cats.CATEGORY_NAMES})
    for name in cats.DOMAIN_CATEGORIES:
        assert f"- {name} (" not in text


def test_the_migration_drops_exactly_the_moved_categories() -> None:
    module = _migration()
    assert module._MOVED == cats.DOMAIN_CATEGORIES
    assert module.kept(["software", "pirs", "attack_surface"]) == ["pirs"]
    assert module.kept('["primary_assets"]') == ["primary_assets"]
    assert module.kept(None) is None


def test_the_migration_names_every_inventory_function_current_and_former() -> None:
    module = _migration()
    # The migration is frozen at #5188: the current names and their former names of then.
    former = {
        "upsert_organization_rows",
        "remove_organization_rows",
        "run_organization_import",
        "list_organization_syncs",
        "create_organization_sync",
        "update_organization_sync",
        "run_organization_sync",
    }
    assert set(write_mod.INVENTORY_WRITE_TOOL_NAMES) | former == module._INVENTORY_FUNCTIONS


def test_the_migration_splits_the_binding_without_widening_a_scope() -> None:
    split = _migration().split_selection
    # A binding gains the inventory group next to the profile group.
    assert split(["web", "organization_context"], None) == (["web", "organization_context", "inventory"], None)
    # A scoped list moves the inventory functions it names.
    ids, allowed = split(
        ["organization_context"], {"organization_context": ["update_organization", "upsert_organization_rows"]}
    )
    assert ids == ["organization_context", "inventory"]
    assert allowed == {"organization_context": ["update_organization"], "inventory": ["upsert_organization_rows"]}
    # A scoped list that named none of them gives an empty inventory list.
    _, allowed = split(["organization_context"], {"organization_context": ["update_organization"]})
    assert allowed == {"organization_context": ["update_organization"], "inventory": []}
    # Idempotent.
    again = split(ids, allowed)
    assert again == (ids, allowed)
    # A row without the profile group is untouched.
    assert split(["web"], {"web": ["web_fetch"]}) == (["web"], {"web": ["web_fetch"]})
