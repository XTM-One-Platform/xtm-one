"""A device's identifiers are never listed as hosts the inventory lacks (#6306).

A Defender device vulnerability names one laptop by its name, its 40-hex machine id and its directory
(Entra) device id. The gate judged each value alone, so the directory id the inventory did not hold by
name was recorded as an unmatched host and the case listed it under "not in inventory". Shape of case
4bab235d: laptop ``lapt-x`` matched by name, its directory id listed apart.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any

from app.services.ctem.assets.opaque_ids import is_opaque_identifier
from app.services.ctem.assets.primary_assets import decision_unmatched_assets
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization.profile import AssetEntry, OrganizationProfile

DIRECTORY_ID = "d08d26c6-e8ed-4e75-8669-a944b6b9a806"
MACHINE_ID = "0123456789abcdef0123456789abcdef01234567"


def _profile(*assets: AssetEntry) -> OrganizationProfile:
    return OrganizationProfile(assets_exposure=list(assets) or [AssetEntry(name="lapt-x")])


def _facts(assets: list[str], **extra: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="vulnerability",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1",
        source_provider="defender",
        source_external_id="defender-finding-1",
        evidence={"assets": assets, "cve_id": "CVE-2026-1", **extra},
    )


def _defender(assets: list[str]) -> gate.SignalFacts:
    return _facts(assets, event="defender_device_vulnerability")


def test_a_device_finding_matched_by_name_records_none_of_its_other_identifiers() -> None:
    out = gate.resolve(_profile(), _defender(["lapt-x", MACHINE_ID, DIRECTORY_ID, "LAPT-X.corp"]))
    assert [a.name for a in out.assets] == ["lapt-x"]
    assert out.unmatched_assets == []


def test_a_device_finding_matching_nothing_lists_its_name_never_its_ids() -> None:
    out = gate.resolve(_profile(AssetEntry(name="other")), _defender(["ghost-1", MACHINE_ID, DIRECTORY_ID]))
    assert out.assets == []
    assert out.unmatched_assets == ["ghost-1"]


def test_named_hosts_are_unchanged() -> None:
    out = gate.resolve(_profile(AssetEntry(name="A")), _facts(["ghost-1"]))
    assert out.unmatched_assets == ["ghost-1"]
    # A host evidence that is not device-scoped keeps its other named hosts.
    assert gate.resolve(_profile(AssetEntry(name="A")), _facts(["A", "ghost-2"])).unmatched_assets == ["ghost-2"]


def test_a_bare_directory_id_alone_is_never_listed_as_a_host() -> None:
    assert gate.resolve(_profile(), _facts([DIRECTORY_ID])).unmatched_assets == []
    assert gate.resolve(_profile(), _facts([MACHINE_ID.upper()])).unmatched_assets == []
    record = gate.decide(_profile(), _facts([DIRECTORY_ID, "ghost-1"]), today=date(2026, 12, 20)).record
    assert record["reconcile"]["unmatched_assets"] == ["ghost-1"]


def test_an_evidence_value_equal_to_an_inventory_device_id_or_serial_is_known() -> None:
    laptop = AssetEntry(name="lapt-y", device_id=DIRECTORY_ID.upper(), serial="SN-42")
    assert gate.resolve(_profile(laptop), _facts(["sn-42"])).unmatched_assets == []
    # The inventory records read past the profile's cap are read the same way.
    facts = _facts(["SN-43"])
    facts = replace(facts, evidence_inventory=(AssetEntry(name="lapt-z", serial="sn-43"),))
    assert gate.resolve(_profile(AssetEntry(name="A")), facts).unmatched_assets == []


def test_a_stored_decision_with_a_directory_id_shows_the_named_hosts_only() -> None:
    decision = {"reconcile": {"assets": ["lapt-x"], "unmatched_assets": [DIRECTORY_ID, "ghost-1", MACHINE_ID]}}
    assert decision_unmatched_assets(decision) == ["ghost-1"]


def test_the_opaque_shapes() -> None:
    assert is_opaque_identifier(DIRECTORY_ID)
    assert is_opaque_identifier("{" + DIRECTORY_ID.upper() + "}")
    assert is_opaque_identifier(MACHINE_ID)
    assert is_opaque_identifier("0123456789abcdef0123456789abcdef")
    for host in ("lapt-x", "srv-web-01.corp.example", "10.0.0.5", "deadbeef", "web-0123456789abcdef"):
        assert not is_opaque_identifier(host)
