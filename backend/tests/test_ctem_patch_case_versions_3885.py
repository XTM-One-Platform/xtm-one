# SPDX-License-Identifier: Apache-2.0

"""#3885: a patch case with a known fix per product tracks its running versions like an upgrade case.

A browser CVE fixed in two products (``{"Google Chrome": "157.0.8103.50", "Microsoft Edge":
"157.0.4341.57"}``) reads each product against its own fix, across platforms; an asset running
both counts once with its worst status; the affected assets list the exposed ones first and the
case is fixed in the inventory once every asset runs its fix or later.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_flaw, inventory_rows
from app.services.ctem.assets import case_versions as versions


def _case(**kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "remediation_kind": "patch",
        "product_label": "Google Chrome",
        "fixed_version": None,
        "fixed_versions": {"Google Chrome": "157.0.8103.50", "Microsoft Edge": "157.0.4341.57"},
    }
    return SimpleNamespace(**{**base, **kw})


def _answer(devices: dict[str, tuple[str, str]], fixed: str) -> dict[str, Any]:
    """A ``with_devices`` answer of one product: ``{asset: (version, status)}``."""
    return {
        "versions": [
            {"version": v, "platform": None, "asset_count": 1, "asset_ids": [a], "sources": ["defender"]}
            for a, (v, _s) in devices.items()
        ],
        "fixed_version": fixed,
        "devices": {a: {"versions": [v], "status": s, "sources": ["defender"]} for a, (v, s) in devices.items()},
    }


def test_patch_products_read_the_per_product_map_then_the_single_fix() -> None:
    assert versions.patch_products(_case()) == [
        ("Google Chrome", "157.0.8103.50"),
        ("Microsoft Edge", "157.0.4341.57"),
    ]
    single = _case(fixed_versions={}, product_label="Mozilla Firefox", fixed_version="140.0")
    assert versions.patch_products(single) == [("Mozilla Firefox", "140.0")]
    assert versions.patch_products(_case(fixed_versions={}, fixed_version=None)) == []
    assert versions.patch_products(_case(remediation_kind="upgrade")) == []
    assert versions.tracks_versions("patch") and versions.tracks_versions("upgrade")
    assert not versions.tracks_versions("config")


def test_a_patch_fix_is_one_version_whatever_the_platform() -> None:
    """A browser runs on Windows and macOS: its fixed build applies to both, never 'unverified'."""
    rows = [
        {
            "vendor": "Google",
            "product": "Chrome",
            "version": "158.0.8127.10",
            "asset_ids": ["a"],
            "platform": "Windows",
        },
        {"vendor": "Google", "product": "Chrome", "version": "156.0.1", "asset_ids": ["b"], "platform": "macOS"},
    ]
    upgrade = versions.running_versions(rows, product_label="Google Chrome", fixed_version="157.0.8103.50")
    assert upgrade is not None and upgrade["platform_unverified"] is True
    # #6750: the affected range its source states says the later major is past it.
    flaw = case_flaw.CaseFlaw((("Chrome 157.0.8103.50", "<157.0.8103.50"),))
    patch = versions.running_versions(
        rows, product_label="Google Chrome", fixed_version="157.0.8103.50", platform_neutral=True, flaw=flaw
    )
    assert patch is not None and patch["platform_unverified"] is False
    assert (patch["assets_on_fixed"], patch["assets_below_fixed"]) == (1, 1)


def test_an_asset_running_both_products_counts_once_with_its_worst_status() -> None:
    chrome = _answer({"a": ("158.0.8127.10", "fixed"), "b": ("158.0.8127.10", "fixed")}, "157.0.8103.50")
    edge = _answer({"b": ("156.0.4314.58", "below_fixed"), "c": ("158.0.4370.1", "fixed")}, "157.0.4341.57")
    merged = versions.merge_product_answers(
        [("Google Chrome", "157.0.8103.50", chrome), ("Microsoft Edge", "157.0.4341.57", edge)], with_devices=True
    )
    assert merged is not None
    assert merged["asset_count"] == 3
    assert (merged["assets_on_fixed"], merged["assets_below_fixed"], merged["assets_not_comparable"]) == (2, 1, 0)
    assert merged["devices"]["b"]["status"] == "below_fixed"
    assert merged["devices"]["b"]["versions"] == ["Google Chrome 158.0.8127.10", "Microsoft Edge 156.0.4314.58"]
    assert merged["fixed_versions"] == {"Google Chrome": "157.0.8103.50", "Microsoft Edge": "157.0.4341.57"}
    assert merged["fixed_version"] is None
    assert not versions.all_on_fixed(merged)


def test_every_asset_on_its_fix_is_fixed_in_the_inventory() -> None:
    chrome = _answer({"a": ("158.0.8127.10", "fixed")}, "157.0.8103.50")
    edge = _answer({"b": ("158.0.4370.1", "fixed")}, "157.0.4341.57")
    merged = versions.merge_product_answers(
        [("Google Chrome", "157.0.8103.50", chrome), ("Microsoft Edge", "157.0.4341.57", edge)]
    )
    assert merged is not None and versions.all_on_fixed(merged)
    assert "devices" not in merged


def test_an_unread_inventory_is_not_an_empty_one() -> None:
    assert versions.merge_product_answers([("Google Chrome", "1", None)]) is None
    empty = {"devices": {}}
    assert versions.merge_product_answers([("Google Chrome", "1", empty)], with_devices=True) == {"devices": {}}
    assert versions.merge_product_answers([("Google Chrome", "1", empty)]) is None


async def test_for_case_reads_each_product_against_its_own_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str | None, bool]] = []
    states = {
        "Google Chrome": {"a": ("158.0.8127.10", "fixed")},
        "Microsoft Edge": {"b": ("158.0.4370.1", "fixed")},
    }

    async def _read(_db: Any, _org: Any, **kw: Any) -> dict[str, Any]:
        calls.append((kw["product_label"], kw["fixed_version"], kw["platform_neutral"]))
        return _answer(states[kw["product_label"]], kw["fixed_version"])

    async def _members(_db: Any, _case: Any) -> tuple[list[str], list[dict[str, Any]]]:
        # #5928: both members resolved, both products named with a fix.
        return ["Google Chrome", "Microsoft Edge"], [{"name": "a", "asset_id": "a"}, {"name": "b", "asset_id": "b"}]

    monkeypatch.setattr(versions, "read_running_versions", _read)
    monkeypatch.setattr(versions, "patch_member_rows", _members)
    case = _case()
    answer = await versions.for_case(SimpleNamespace(), case, with_devices=True)
    assert calls == [("Google Chrome", "157.0.8103.50", True), ("Microsoft Edge", "157.0.4341.57", True)]
    assert answer is not None and set(answer["devices"]) == {"a", "b"}
    assert await versions.fixed_in_inventory(SimpleNamespace(), case) is True
    states["Microsoft Edge"] = {"b": ("156.0.4314.58", "below_fixed")}
    assert await versions.fixed_in_inventory(SimpleNamespace(), case) is False


async def test_a_patch_case_without_a_known_fix_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _read(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise AssertionError("no inventory read without a fix")

    monkeypatch.setattr(versions, "read_running_versions", _read)
    case = _case(fixed_versions={}, fixed_version=None)
    assert await versions.for_case(SimpleNamespace(), case) is None
    assert await versions.fixed_in_inventory(SimpleNamespace(), case) is False


def test_the_exposed_assets_come_first_and_only_they_are_counted() -> None:
    answer = {
        "assets": [
            {"name": "laptop-1", "status": "fixed"},
            {"name": "macbook-2", "status": "below_fixed"},
            {"name": "laptop-3"},
            {"name": "laptop-4", "status": "fixed"},
        ],
        "asset_count": 4,
    }
    shown = versions.exposed_first(answer)
    assert [a["name"] for a in shown["assets"]] == ["macbook-2", "laptop-3", "laptop-1", "laptop-4"]
    assert (shown["exposed_count"], shown["fixed_count"]) == (2, 2)


def test_the_assets_read_compares_a_mixed_platform_patch_case_with_its_one_fix() -> None:
    rows = [
        {
            "name": "laptop-1",
            "asset_id": "a1",
            "vendor": "Google",
            "product": "Chrome",
            "version": "157.0.8103.60",
            "platform": "windows",
            "sources": ["defender"],
        },
        {
            "name": "macbook-2",
            "asset_id": "a2",
            "vendor": "Google",
            "product": "Chrome",
            "version": "157.0.8103.50",
            "platform": "macos",
            "sources": ["intune"],
        },
        {
            "name": "laptop-3",
            "asset_id": "a3",
            "vendor": "Google",
            "product": "Chrome",
            "version": "156.0.1",
            "platform": "windows",
            "sources": ["defender"],
        },
    ]
    neutral = inventory_rows.versions_on_assets(
        rows, product_label="Google Chrome", fixed_version="157.0.8103.50", platform_neutral=True
    )
    assert {name: e["status"] for name, e in neutral.items()} == {
        "laptop-1": "fixed",
        "macbook-2": "fixed",
        "laptop-3": "below_fixed",
    }
    assert not any("status_reason" in e for e in neutral.values())
    strict = inventory_rows.versions_on_assets(rows, product_label="Google Chrome", fixed_version="157.0.8103.50")
    assert strict["laptop-1"]["status"] == "not_comparable"
