# SPDX-License-Identifier: Apache-2.0

"""#6610: a finding that names its device keeps the device's primary asset when the CVE's product is a bare OS name.

A named Mac whose inventory record lists ``mac_os`` was watchlisted ``primary_asset_below_policy``: the hop to its
primary asset was ``family_only`` (#2680), a rule meant for a CVE that names no device. A named device whose own OS
build is at or above the CVE's fix still opens no case: it waits in ``to_validate`` with that reason.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

TODAY = date(2026, 12, 25)
CVE = "CVE-2026-6610"
FLEET = "Employee devices"
KEY = pa.primary_asset_key(FLEET)
FIXES = ["10.0.17763.9487"]


def _profile(*devices: str, criticality: str = "high", asset_criticality: str = "", **policy: Any) -> Any:
    asset = {"criticality": asset_criticality} if asset_criticality else {}
    return oc.parse_profile(
        {
            "assets_exposure": [{"name": name, **asset} for name in devices],
            "primary_assets": [{"name": FLEET, "criticality": criticality}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium", **policy},
        }
    )


def _device(
    name: str, os_family: str, *products: str, builds: tuple[str, ...] = (), group: str = "", linked: bool = True
) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={p.lower(): p for p in products},
        os_family=os_family,
        os_builds=set(builds),
    )
    if linked:
        kind, through = ("asset_group", group) if group else ("asset", name)
        reacher.links.append((pa.Link(KEY, "rule", ("used_by",)), kind, through))
    return reacher


def _index(*devices: pa.Reacher) -> pa.PrimaryAssetIndex:
    return pa.PrimaryAssetIndex(loaded=True, reachers=list(devices))


def _finding(software: str, *assets: str, **evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="vulnerability",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="defender",
        source_external_id="finding-1",
        evidence={
            "event": "defender_device_vulnerability",
            "software": [software],
            "cve_id": CVE,
            "kev": True,
            "cvss": 8.8,
            **({"assets": list(assets)} if assets else {}),
            **evidence,
        },
    )


def _decide(facts: gate.SignalFacts, *devices: pa.Reacher, **profile: Any) -> gate.Decision:
    names = [d.name for d in devices]
    return gate.decide(_profile(*names, **profile), facts, primary_assets=_index(*devices), today=TODAY)


# The reported case and its variants ------------------------------------------------------------


@pytest.mark.parametrize("connected", [True, False])
@pytest.mark.parametrize(
    ("os_family", "products"),
    [("macOS", ("mac_os",)), ("macOS", ()), ("", ("mac_os",))],
    ids=["family-and-product-row", "no-product-row", "unknown-family"],
)
def test_a_named_mac_is_in_scope_whatever_its_inventory_record_lists(
    connected: bool, os_family: str, products: tuple[str, ...]
) -> None:
    decision = gate.decide(
        _profile("MAC-01"),
        _finding("mac_os", "MAC-01", installed_version="26.6.2.0"),
        scenarios=gate.ScenarioIndex(connected=connected),
        primary_assets=_index(_device("MAC-01", os_family, *products)),
        today=TODAY,
    )
    assert (decision.outcome, decision.record["reason_code"]) == ("case", "in_scope")
    assert decision.record["scope"]["criticality"] == "high"


def test_two_macs_with_the_same_finding_get_the_same_decision() -> None:
    """The pair seen on a platform: one record with a ``mac_os`` product row, one without."""
    devices = (_device("MAC-A", "macOS"), _device("MAC-B", "macOS", "mac_os"))
    decided = [_decide(_finding("mac_os", name), *devices) for name in ("MAC-A", "MAC-B")]
    assert [d.record["reason_code"] for d in decided] == ["in_scope", "in_scope"]
    assert decided[0].severity == decided[1].severity


@pytest.mark.parametrize(("software", "os_family"), [("Windows", "Windows"), ("Linux", "Linux")])
def test_a_named_windows_or_linux_device_keeps_its_primary_asset(software: str, os_family: str) -> None:
    decision = _decide(_finding(software, "HOST-01"), _device("HOST-01", os_family, software))
    assert decision.record["reason_code"] == "in_scope" and decision.record["scope"]["criticality"] == "high"
    hop = decision.record["reconcile"]["primary_assets"][0]
    # Naming the device does not prove the version.
    assert hop["family_only"] is False and hop["version_verified"] is False and "fixed_build" not in hop


def test_the_named_device_counts_in_assets() -> None:
    index = _index(_device("MAC-01", "macOS", "mac_os"), _device("MAC-02", "macOS", "mac_os"))
    row = index.totals(["mac_os"], ["mac-01"], keys_only=True)[KEY]
    assert row == {"assets": 1, "direct": 1, "via_group": 0}
    # Named beside the family reach of the others: each on its own side.
    assert index.totals(["mac_os"], ["mac-01"])[KEY] == {"assets": 1, "direct": 1, "via_group": 0, "family_only": 1}


# What stays as it was ---------------------------------------------------------------------------


@pytest.mark.parametrize(("software", "os_family"), [("macOS", "macOS"), ("Windows", "Windows")])
def test_a_cve_that_names_no_device_stays_family_only(software: str, os_family: str) -> None:
    decision = _decide(_finding(software), _device("HOST-01", os_family, software))
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")
    assert [h["family_only"] for h in decision.record["reconcile"]["primary_assets"]] == [True]
    assert decision.record["reconcile"]["primary_asset_totals"][KEY]["assets"] == 0


def test_a_named_device_with_no_link_stays_below_policy() -> None:
    decision = _decide(_finding("mac_os", "MAC-01"), _device("MAC-01", "macOS", "mac_os", linked=False))
    assert (decision.outcome, decision.record["reason_code"]) == ("watchlist", "primary_asset_below_policy")


def test_a_named_device_with_an_inferred_version_stays_to_validate() -> None:
    decision = _decide(
        _finding("mac_os", "MAC-01", version_basis="inferred"),
        _device("MAC-01", "macOS", "mac_os"),
    )
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")


def test_only_the_named_device_is_reached() -> None:
    decision = _decide(
        _finding("mac_os", "MAC-01"), _device("MAC-01", "macOS", "mac_os"), _device("MAC-02", "macOS", "mac_os")
    )
    assert [h["asset"] for h in decision.record["reconcile"]["primary_assets"]] == ["MAC-01"]


def test_a_threat_naming_a_host_and_bare_windows_waits_for_a_person() -> None:
    """Was ``primary_asset_below_policy``: the host is named, no running version is proven."""
    facts = replace(
        _finding("Windows", "HOST-01"),
        trigger_path="relevant_threat",
        subject_kind="threat",
        subject_ref="Some Threat",
        source_provider="opencti",
    )
    decision = _decide(facts, _device("HOST-01", "Windows", "Windows"))
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")


# A named device already at the fix ----------------------------------------------------------------


@pytest.mark.parametrize("build", ["10.0.17763.9487", "10.0.17763.9500"])
def test_a_named_device_at_or_above_the_fix_opens_no_case_and_says_why(build: str) -> None:
    decision = _decide(
        _finding("Windows", "PC-01", fixed_versions=FIXES), _device("PC-01", "Windows", "Windows", builds=(build,))
    )
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")
    assert decision.record["reason_params"] == {"assets": 1, "kind": "fixed_build"}
    assert "at or above the CVE's fix" in decision.record["reason"]
    assert decision.record["scope"]["criticality"] is None
    assert decision.record["reconcile"]["primary_assets"][0]["fixed_build"] is True
    assert decision.record["reconcile"]["primary_asset_totals"][KEY]["assets"] == 0


def test_the_fixed_build_reason_holds_without_a_primary_asset_minimum() -> None:
    decision = _decide(
        _finding("Windows", "PC-01", fixed_versions=FIXES),
        _device("PC-01", "Windows", "Windows", builds=("10.0.17763.9500",)),
        min_primary_asset_criticality="",
    )
    assert decision.record["reason_params"].get("kind") == "fixed_build"


def test_a_fixed_device_the_policy_leaves_out_anyway_keeps_the_policy_reason() -> None:
    decision = _decide(
        _finding("Windows", "PC-01", fixed_versions=FIXES),
        _device("PC-01", "Windows", "Windows", builds=("10.0.17763.9500",)),
        criticality="low",
    )
    assert (decision.outcome, decision.record["reason_code"]) == ("watchlist", "primary_asset_below_policy")


def test_a_case_opened_on_the_devices_own_criticality_is_unchanged() -> None:
    """The fixed build adds no case; it removes none the device's own criticality already opened."""
    decision = _decide(
        _finding("Windows", "PC-01", fixed_versions=FIXES),
        _device("PC-01", "Windows", "Windows", builds=("10.0.17763.9500",)),
        asset_criticality="high",
        min_primary_asset_criticality="",
    )
    assert decision.record["reason_code"] == "in_scope"


@pytest.mark.parametrize("builds", [("10.0.17763.9000",), ("10.0.26100.100",), ()], ids=["below", "other-line", "none"])
def test_a_named_device_not_proven_fixed_is_in_scope(builds: tuple[str, ...]) -> None:
    decision = _decide(
        _finding("Windows", "PC-01", fixed_versions=FIXES), _device("PC-01", "Windows", "Windows", builds=builds)
    )
    assert decision.record["reason_code"] == "in_scope"
    assert decision.record["reconcile"]["primary_asset_totals"][KEY] == {"assets": 1, "direct": 1, "via_group": 0}


@pytest.mark.parametrize("fixed_first", [True, False])
def test_one_named_device_not_fixed_brings_the_group_in_scope(fixed_first: bool) -> None:
    fixed = _device("PC-FIXED", "Windows", "Windows", builds=("10.0.17763.9500",), group="PCs")
    unknown = _device("PC-OLD", "Windows", "Windows", group="PCs")
    devices = (fixed, unknown) if fixed_first else (unknown, fixed)
    decision = _decide(_finding("Windows", "PC-FIXED", "PC-OLD", fixed_versions=FIXES), *devices)
    assert decision.record["reason_code"] == "in_scope"
    hops = decision.record["reconcile"]["primary_assets"]
    assert [(h["asset"], h["family_only"], "fixed_build" in h) for h in hops] == [("PC-OLD", False, False)]


# With the macOS comparison of #6609 -----------------------------------------------------------------

MAC_CPE = "cpe:2.3:o:apple:macos:*:*:*:*:*:*:*:*"
MAC_FIXES = ["26.7.2"]


@pytest.mark.parametrize("software", ["macOS", "mac_os", MAC_CPE])
def test_a_named_mac_at_its_fix_waits_for_a_person(software: str) -> None:
    decision = _decide(
        _finding(software, "MAC-01", fixed_versions=MAC_FIXES),
        _device("MAC-01", "macOS", "macOS", "mac_os", builds=("26.7.2",)),
    )
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")
    assert decision.record["reason_params"] == {"assets": 1, "kind": "fixed_build"}
    row = decision.record["reconcile"]["primary_asset_totals"][KEY]
    assert row["assets"] == 0 and row["family_only"] == 1 and "not_affected" not in row


@pytest.mark.parametrize("software", ["macOS", "mac_os", MAC_CPE])
def test_a_named_mac_below_its_fix_is_verified_and_in_scope(software: str) -> None:
    decision = _decide(
        _finding(software, "MAC-01", fixed_versions=MAC_FIXES),
        _device("MAC-01", "macOS", "macOS", "mac_os", builds=("26.5.2",)),
    )
    assert decision.record["reason_code"] == "in_scope"
    assert decision.record["reconcile"]["primary_assets"][0]["version_basis"] == "below_fix"


@pytest.mark.parametrize(
    ("build", "reason", "basis"), [("26.7.2", "version_not_verified", None), ("26.5.2", "in_scope", "below_fix")]
)
@pytest.mark.parametrize("products", [("macOS",), ("macOS", "mac_os"), ()])
def test_the_spelling_of_the_os_in_the_record_changes_no_decision(
    products: tuple[str, ...], build: str, reason: str, basis: str | None
) -> None:
    """The source writes ``mac_os``; a record that only says ``macOS`` is compared with the fix all the same."""
    decision = _decide(
        _finding("mac_os", "MAC-01", fixed_versions=MAC_FIXES), _device("MAC-01", "macOS", *products, builds=(build,))
    )
    assert decision.record["reason_code"] == reason
    assert decision.record["reconcile"]["primary_assets"][0]["version_basis"] == basis


def test_a_product_beside_the_os_is_never_read_as_the_os() -> None:
    """Safari is not in the record: the fixed OS version says nothing about it."""
    facts = _finding("mac_os", "MAC-01", fixed_versions={"macOS": "26.7.2"})
    facts.evidence["software"] = ["mac_os", "Safari"]
    decision = _decide(facts, _device("MAC-01", "macOS", "macOS", builds=("26.7.2",)))
    assert decision.record["reason_code"] == "in_scope"


def test_an_unnamed_mac_at_its_fix_stays_not_affected() -> None:
    index = _index(_device("MAC-01", "macOS", "macOS", builds=("26.7.2",)))
    hop = index.reach(["macOS"], fixed_version=MAC_FIXES)[0]
    assert hop["version_not_affected"] is True and "fixed_build" not in hop
    assert index.totals(["macOS"], fixed_version=MAC_FIXES)[KEY]["not_affected"] == 1


@pytest.mark.parametrize(
    ("software", "os_family", "fixes", "build", "found"),
    [
        ("Windows", "Windows", FIXES, "10.0.17763.9500", "10.0.17763.9000"),
        ("macOS", "macOS", MAC_FIXES, "26.7.2", "26.5.2"),
    ],
)
def test_an_older_finding_never_overrides_the_fixed_version_of_a_named_device(
    software: str, os_family: str, fixes: list[str], build: str, found: str
) -> None:
    device = _device("HOST-01", os_family, software, builds=(build,))
    device.cve_versions = {CVE: {found}}
    decision = _decide(_finding(software, "HOST-01", fixed_versions=fixes), device)
    assert decision.record["reason_params"].get("kind") == "fixed_build"


# The cited asset -------------------------------------------------------------------------------------


@pytest.mark.parametrize("verified_first", [True, False])
def test_a_named_hop_never_replaces_a_verified_one(verified_first: bool) -> None:
    verified = _device("PC-VERIFIED", "Windows", "Windows", builds=("10.0.17763.9000",), group="PCs")
    unknown = _device("PC-UNKNOWN", "Windows", "Windows", group="PCs")
    index = _index(*((verified, unknown) if verified_first else (unknown, verified)))
    hits = index.reach(["Windows"], ["pc-verified", "pc-unknown"], keys_only=True, fixed_version=FIXES)
    assert [(h["asset"], h["version_verified"]) for h in hits] == [("PC-VERIFIED", True)]


# The signals already held ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_held_recheck_takes_these_signals_within_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "primary_asset_below_policy" in store.HELD_BY_SCOPE
    rows = [SimpleNamespace(id=n, state="watchlist") for n in range(5)]

    async def held(_db: Any, **_kw: Any) -> list[Any]:
        return rows

    async def decide_again(_db: Any, picked: list[Any], **_kw: Any) -> dict[str, int]:
        for row in picked:
            row.state = _decide(_finding("mac_os", "MAC-01"), _device("MAC-01", "macOS", "mac_os")).state
        return {"confirmed": sum(row.state == "confirmed" for row in picked)}

    monkeypatch.setattr(store, "_held_for_recheck", held)
    monkeypatch.setattr(store, "_decide_again", decide_again)
    counts = await store.recheck_held(
        object(),  # type: ignore[arg-type]
        organization_id=UUID(int=6610),
        since=datetime(2026, 12, 25, tzinfo=UTC),
        open_budget=3,
    )
    assert counts == {"confirmed": 3, "capped": 2}
