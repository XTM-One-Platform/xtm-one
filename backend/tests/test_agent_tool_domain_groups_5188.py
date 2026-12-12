"""#5188 slice 4: the inventory writes are their own built-in group, and the
inventory and CTEM categories leave the organization context selections."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.services import organization_context_categories as cats
from app.services.builtin_tool_catalog import build_builtin_tool_catalog
from app.services.builtin_tool_groups import BUILTIN_TOOL_GROUPS
from app.services.builtin_tools import organization_context_write as write_mod

_MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic/versions/o5188orgcats01_drop_inventory_ctem_org_categories.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location("o5188orgcats01", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_inventory_group_holds_the_inventory_writes_and_the_profile_group_none() -> None:
    catalog = build_builtin_tool_catalog(include_disabled=True)
    inventory = {d["name"] for d in catalog["inventory"]}
    profile = {d["name"] for d in catalog["organization_context"]}
    assert inventory == set(write_mod.INVENTORY_WRITE_TOOL_NAMES)
    assert not inventory & profile
    assert "update_organization" in profile


def test_the_inventory_group_is_stamped_and_bound_by_an_administrator() -> None:
    defs, executor = write_mod.build_inventory_write_tools(user_id=None, caller_is_admin=False)
    assert {d.source for d in defs} == {"builtin:inventory"}
    assert executor.handler("update_organization") is None
    assert executor.handler("upsert_inventory_rows") is not None
    group = next(g for g in BUILTIN_TOOL_GROUPS if g.id == "inventory")
    assert group.bind_admin_only and group.agent_keyed
    assert "inventory" in write_mod.ADMIN_BOUND_BUILTIN_TOOL_IDS
    assert write_mod.refused_admin_bound_ids(["inventory"], caller_is_admin=False) == ["inventory"]


def test_the_inventory_group_is_wired_only_for_an_administrator() -> None:
    assert write_mod.offers_inventory_write(["inventory"], acting_user_id="u", acting_is_admin=True)
    assert not write_mod.offers_inventory_write(["inventory"], acting_user_id="u", acting_is_admin=False)
    assert not write_mod.offers_inventory_write(["organization_context"], acting_user_id="u", acting_is_admin=True)


def test_the_profile_group_keeps_the_former_names_of_its_own_tools_only() -> None:
    defs, _ = write_mod.build_organization_context_write_tools(user_id=None, caller_is_admin=False)
    aliases = {alias for d in defs for alias in d.aliases}
    assert "update_organization_context" in aliases
    assert "upsert_organization_rows" not in aliases
    inv_defs, _ = write_mod.build_inventory_write_tools(user_id=None, caller_is_admin=False)
    assert "upsert_organization_rows" in {alias for d in inv_defs for alias in d.aliases}


@pytest.mark.parametrize("name", sorted(cats.DOMAIN_CATEGORIES))
def test_a_selection_naming_a_moved_category_is_refused_and_a_stored_one_dropped(name: str) -> None:
    assert name in cats.CATEGORY_NAMES  # still read for one release, under a pointer
    with pytest.raises(ValueError, match="moved to the inventory and CTEM tools"):
        cats.check_categories([name])
    assert cats.normalize_categories([name, "pirs"]) == ["pirs"]
    assert name not in cats.available_names()


def test_the_moved_categories_each_name_their_tool() -> None:
    from app.services.builtin_tools.ctem_settings import MOVED_CATEGORIES

    assert set(MOVED_CATEGORIES) == cats.DOMAIN_CATEGORIES


def test_the_migration_drops_exactly_the_moved_categories() -> None:
    module = _migration()
    assert module._MOVED == cats.DOMAIN_CATEGORIES
    assert module.kept(["software", "pirs", "attack_surface"]) == ["pirs"]
    assert module.kept('["primary_assets"]') == ["primary_assets"]
    assert module.kept(None) is None


def test_the_migration_names_every_inventory_function_current_and_former() -> None:
    module = _migration()
    expected = set(write_mod.INVENTORY_WRITE_TOOL_NAMES) | {
        former for name in write_mod.INVENTORY_WRITE_TOOL_NAMES for former in write_mod.former_names(name)
    }
    assert expected == module._INVENTORY_FUNCTIONS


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
