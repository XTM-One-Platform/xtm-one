# SPDX-License-Identifier: Apache-2.0

"""#7459: the two ages of the inventory: one stale threshold of 30 days, and the removal after 90, on by default."""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.assets import live_devices
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.scoping import scope_gate
from app.services.organization import profile as org_context


def _problem(before: dict[str, Any] | None, **values: Any) -> str:
    return org_context.retention_problem(before, org_context.parse_profile(values))


def test_the_defaults_are_30_and_90_days_and_every_reader_shares_the_first() -> None:
    profile = org_context.parse_profile({})
    assert profile.attack_surface.stale_after_days == 30
    assert live_devices.DEFAULT_STALE_DAYS == scope_gate.DEFAULT_STALE_DAYS == 30
    assert (profile.asset_retention.enabled, profile.asset_retention.remove_after_days) == (True, 90)


def test_a_stored_threshold_is_kept() -> None:
    assert org_context.parse_profile({"attack_surface": {"stale_after_days": 45}}).attack_surface.stale_after_days == 45


@pytest.mark.parametrize("days", [30, 20])
def test_an_asset_is_never_removed_before_it_is_stale(days: int) -> None:
    assert "must be more than the 30 days" in _problem(None, asset_retention={"remove_after_days": days})
    assert not _problem(None, asset_retention={"remove_after_days": days, "enabled": False})


def test_a_save_of_another_field_never_answers_for_the_two_ages() -> None:
    held = org_context.parse_profile(
        {"attack_surface": {"stale_after_days": 120}, "asset_retention": {"remove_after_days": 90}}
    ).model_dump(mode="json")
    assert not _problem(held, **{**held, "name": "Acme"})
    assert _problem(held, **{**held, "attack_surface": {"stale_after_days": 100}})


def test_the_profile_tools_reach_the_two_settings() -> None:
    from app.services.organization import profile_changes

    assert {"attack_surface.stale_after_days", "asset_retention"} <= set(profile_changes.PROPOSABLE_EXPOSURE_PATHS)


def test_only_the_asset_search_offers_the_stale_filter() -> None:
    """The other two reads that share its filters do not judge the age: offered there, it would be ignored."""
    from app.services.builtin_tools.inventory_query import build_inventory_query_tools

    tools = {tool.name: tool.input_schema["properties"] for tool in build_inventory_query_tools()[0]}
    assert [name for name, properties in tools.items() if "stale" in properties] == ["search_assets"]


def test_a_name_removed_as_unseen_is_told_from_one_its_source_deleted() -> None:
    gone = [("pc-1", "r-1", "defender"), ("pc-2", "r-2", "defender")]
    out = retire.retired_of(["pc-1", "pc-2"], [], gone, unseen={"r-1"})
    assert {key: hit.unseen for key, hit in out.items()} == {"pc-1": True, "pc-2": False}
    assert {hit.evidence for hit in out.values()} == {retire.REMOVED}
