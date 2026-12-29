# SPDX-License-Identifier: Apache-2.0

"""#7269: a CVE is never closed "not affected" while a device the signal is about is missing or below the fix (pure)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from app.services.ctem.assets import device_versions as dv
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

FIX = "157.0.8103.50"
OLD, FIXED = "156.0.8078.79", "157.0.8103.60"
CHROME = "Google Chrome"
OPAQUE = "6f1d3c52-8a0b-4d57-9c3e-2b7f5a1e0d94"
CLOSED = ("discarded", "version_not_affected")
HELD = ("to_validate", "version_not_verified")


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _device(name: str, version: str) -> pa.Reacher:
    device = pa.Reacher(name=name, keys={name}, products={"google chrome": CHROME}, os_family="Windows")
    device.versioned, device.versions = {CHROME}, {CHROME: {version}}
    device.links.append((pa.Link(pa.primary_asset_key("Workstations"), "manual"), "asset", name))
    return device


def _profile(*assets: dict[str, Any]) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Workstations", "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
            "assets_exposure": list(assets),
        }
    )


def _facts(**evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-523801",
        source_provider="defender",
        evidence={"software": [CHROME], "cve": "CVE-2026-523801", "fixed_version": FIX, "kev": True, **evidence},
    )


def _decide(facts: gate.SignalFacts, *devices: pa.Reacher, assets: Any = (), **kw: Any) -> gate.Decision:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=list(devices), truncated=kw.pop("truncated", False))
    return gate.decide(_profile(*assets), facts, primary_assets=index, today=date(2026, 12, 29), **kw)


def _said(decision: gate.Decision) -> tuple[str, str]:
    return decision.outcome, decision.record["reason_code"]


def test_a_named_device_out_of_the_inventory_holds_the_signal() -> None:
    decision = _decide(_facts(assets=["ws-old"]), _device("ws-ok", FIXED))
    assert _said(decision) == HELD
    assert decision.record["reconcile"]["inventory_devices"]["not_in_inventory"] == ["ws-old"]
    assert "ws-old" in decision.reason


def test_the_four_other_rows_of_the_issue_are_unchanged() -> None:
    old = {"name": "ws-old", "category": "host", "external_id": "ws-old"}
    named = _facts(assets=["ws-old"])
    assert _said(_decide(named)) == ("to_validate", "subject_unresolved")
    assert _said(_decide(named, _device("ws-ok", FIXED), assets=[old])) == ("watchlist", "primary_asset_below_policy")
    for facts in (named, _facts()):
        assert _decide(facts, _device("ws-ok", FIXED), _device("ws-old", OLD)).outcome == "case"


def test_an_opaque_id_and_a_stated_version_hold_the_signal() -> None:
    decision = _decide(_facts(assets=[OPAQUE], installed_version=OLD), _device("ws-ok", FIXED))
    assert _said(decision) == HELD
    checked = gate.signal_devices(_facts(installed_version=OLD), gate.Resolution(software_refs=[CHROME]))
    assert checked.stated == OLD and OLD in checked.held


def test_a_capped_asset_list_and_a_cut_link_index_prove_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "PROFILE_ASSET_CAP", 0)
    capped = _decide(_facts(assets=["ws-old"]), _device("ws-ok", FIXED))
    assert capped.record["reconcile"]["unmatched_assets_skipped"] is True and _said(capped) == HELD
    assert _said(_decide(_facts(), _device("ws-ok", FIXED), truncated=True)) == HELD


def test_every_device_fixed_still_closes_the_signal() -> None:
    assert _said(_decide(_facts(), _device("ws-ok", FIXED))) == CLOSED
    # The device was identified and its installed row is fixed: the older version the source stated is history.
    decision = _decide(
        _facts(assets=[OPAQUE], installed_version=OLD), _device("ws-ok", FIXED), devices=dv.DeviceCheck(compared=1)
    )
    assert _said(decision) == CLOSED
    assert decision.record["reconcile"]["inventory_devices"] == {"compared": 1}


@pytest.mark.parametrize(
    "check",
    [
        dv.DeviceCheck(exposed=("a",), exposed_total=1),
        dv.DeviceCheck(unproven=("a",), unproven_total=1),
        dv.DeviceCheck(stated=OLD),
        dv.DeviceCheck(unread="the read failed"),
    ],
)
def test_each_reason_not_to_close_holds_the_signal(check: dv.DeviceCheck) -> None:
    decision = _decide(_facts(), _device("ws-ok", FIXED), devices=check)
    assert _said(decision) == HELD and decision.record["reason_params"] == {"assets": 1}


def _group(count: int, *rows: tuple[str, str, str], **facts: Any) -> dv.DeviceGroup:
    said = {"repository": False, "os_family": "Windows", "os_version": "", "os_build": "", **facts}
    return dv.DeviceGroup(rows=rows, count=count, devices=((0, uuid.uuid4()),), **said)


def test_groups_are_judged_by_the_rule_of_a_linked_device() -> None:
    old, fixed = _group(3, ("i", CHROME, OLD)), _group(70, ("i", CHROME, FIXED))
    unread, declared = _group(2, ("i", CHROME, "unknown")), _group(1, ("d", CHROME, ""))
    below, unproven, closed = pa.judge_groups(
        [old, fixed, unread, declared], [CHROME], FIX, {CHROME: frozenset({CHROME})}
    )
    assert (below, unproven, closed) == ([old], [unread, declared], [fixed])


def test_a_second_product_of_the_cve_below_its_fix_is_found() -> None:
    refs = ["Acme Reader", "Acme Writer"]
    flaw = pa.FlawVersions(("3.0", "9.0"), named=(("Acme Reader", "3.0"), ("Acme Writer", "9.0")))
    both = _group(1, ("i", "Acme Reader", "3.1"), ("i", "Acme Writer", "8.2"))
    names = {ref: frozenset({ref}) for ref in refs}
    assert pa.judge_groups([both], refs, flaw, names)[0] == [both]


def test_a_policy_exclusion_leaves_out_its_own_devices_only() -> None:
    profile = oc.parse_profile(
        {"prioritization_policy": {"exclusions": [{"kind": "tag", "value": "lab", "reason": "test bench"}]}}
    )
    lab, office = oc.AssetEntry(name="lab-1", tags=["lab"]), oc.AssetEntry(name="ws-old")
    about = gate.about_devices(profile, replace(_facts(), evidence={"assets": ["x"]}), [lab, office], every=True)
    assert about is not None and about.evidence == {"assets": ["ws-old"]}
    assert gate.about_devices(profile, _facts(), [lab], every=False) is None
    assert gate.about_devices(profile, _facts(), [lab], every=True) is not None
