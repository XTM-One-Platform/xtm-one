# SPDX-License-Identifier: Apache-2.0

"""#4282: one gate only; the signal recording keeps every event and the gate places it.

- a version range in brackets never splits the (CVE, product family) dedupe key;
- a bare OS family reference (``Windows``) is compared with the device's OS build against
  the CVE's fix of the same release line: below, ``version_verified`` ``below_fix``; at or
  above, the device is not affected;
- an update of an object already recorded is a sighting, decided again only when a field
  the gate reads changed;
- a CVE parked for a product absent from the inventory is placed by the gate once the
  product is added (the retention side is in ``test_ctem_signal_retention_postgres.py``).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.integrations.providers.opencti import deliveries as opencti
from app.services import ctem_primary_assets as pa
from app.services import ctem_scope_gate as gate
from app.services import ctem_signal_listeners as listeners
from app.services import ctem_signals as signals
from app.services.ctem.signals import listener
from app.services.organization import profile as oc

TODAY = date(2026, 12, 8)
CVE = "CVE-2026-119969"
SERVERS = "Domain controllers"
FIXES = ["10.0.17763.9487", "10.0.20348.5870"]


def _profile(**extra: Any) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": SERVERS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
            **extra,
        }
    )


def _server(name: str, *builds: str) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={"windows": "Windows"},
        os_family="Windows",
        os_builds=set(builds),
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(SERVERS), "rule", ("used_by",)), "asset_group", "All"))
    return reacher


def _relationship(source: str, n: int) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "target_ref": "vulnerability--0001",
            "extensions": {
                opencti.OPENCTI_EXTENSION: {"id": f"internal-{n}", "source_value": source, "target_value": CVE}
            },
        },
    }


def _has_row() -> listener.Listener:
    return next(
        r
        for r in listeners.LISTENERS
        if r.trigger_path == "new_vulnerability" and r.provider == "opencti" and "relationship:has" in r.object_types
    )


# 1. Dedupe key ------------------------------------------------------------------------------


def test_a_range_in_brackets_never_splits_the_family() -> None:
    assert pa.software_family("Windows Server 2019 10.0.17763.0 (<10.0.17763.9487)") == "windows server 2019"
    assert pa.software_family("Windows Server 2022 10.0.20348.0 [< 10.0.20348.5870]") == "windows server 2022"
    assert pa.software_family("hermes-agent >= 0.21.6, < 0.23.2") == "hermes-agent"
    assert pa._name_part("Windows Server 2019 10.0.17763.0 (<10.0.17763.9487)") == "Windows Server 2019 10.0.17763.0"
    # A bracket closed before the range is kept as it was.
    assert pa.software_family("Microsoft Edge (Chromium-based)") == "microsoft edge (chromium-based)"


def test_seventeen_windows_builds_of_one_cve_are_one_signal_per_release_family() -> None:
    row = _has_row()
    keys = set()
    for n in range(17):
        fields = opencti.signal(row, _relationship(f"Windows Server 2019 10.0.17763.{n} (<10.0.17763.9487)", n))
        assert fields is not None
        keys.add(fields["dedupe_key"])
    assert keys == {f"new_vulnerability:opencti:{CVE}"}
    other = opencti.signal(row, _relationship("Windows Server 2022 10.0.20348.1 (<10.0.20348.5870)", 99))
    # #6301: another release family is a sighting of the CVE's one signal, its family in the evidence.
    assert other is not None and other["dedupe_key"] == f"new_vulnerability:opencti:{CVE}"
    assert other["evidence"]["software"] == ["windows server 2022"]


# 2. OS build against the fix of its line -------------------------------------------------------


def test_os_builds_are_read_only_when_they_carry_a_revision() -> None:
    assert pa.os_builds_of({"os_version": "10.0.17763.9000"}) == {"10.0.17763.9000"}
    assert pa.os_builds_of({"os_version": {"value": "Windows 10.0.17763.9000", "source": "mdm"}}) == {"10.0.17763.9000"}
    assert pa.os_builds_of({"os_build": "17763", "os_version": "1809"}) == set()


def test_a_build_below_the_fix_of_its_line_is_verified_below_fix() -> None:
    hits = pa.PrimaryAssetIndex(loaded=True, reachers=[_server("DC-01", "10.0.17763.9000")]).reach(
        ["Windows"], fixed_version=FIXES
    )
    assert len(hits) == 1
    assert hits[0]["version_verified"] is True
    assert hits[0]["version_basis"] == "below_fix"
    assert hits[0]["family_only"] is False


def test_a_build_at_or_above_the_fix_is_not_affected() -> None:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_server("DC-02", "10.0.17763.9500")])
    # #6750: one rule for every system: the device is said not affected, as a Mac is (#6609), never dropped unsaid.
    (hop,) = index.reach(["Windows"], fixed_version=FIXES)
    assert (hop["version_not_affected"], hop["version_verified"]) == (True, False)
    (row,) = index.totals(["Windows"], fixed_version=FIXES).values()
    assert (row["assets"], row["not_affected"]) == (0, 1)


def test_a_build_of_another_line_or_no_build_stays_unverified() -> None:
    for reacher in (_server("DC-03", "10.0.26100.100"), _server("DC-04")):
        hits = pa.PrimaryAssetIndex(loaded=True, reachers=[reacher]).reach(["Windows"], fixed_version=FIXES)
        assert len(hits) == 1
        assert hits[0]["version_verified"] is False and hits[0]["family_only"] is True


def test_the_gate_decides_a_family_only_reach_on_the_os_build() -> None:
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="opencti",
        evidence={"software": ["Windows"], "cvss": 9.8, "fixed_versions": FIXES},
    )
    below = pa.PrimaryAssetIndex(loaded=True, reachers=[_server("DC-01", "10.0.17763.9000")])
    fixed = pa.PrimaryAssetIndex(loaded=True, reachers=[_server("DC-02", "10.0.17763.9500")])
    unknown = pa.PrimaryAssetIndex(loaded=True, reachers=[_server("DC-04")])
    decided = gate.decide(_profile(), facts, primary_assets=below, today=TODAY)
    if decided.record["reconcile"].get("fixed_versions"):
        assert decided.record.get("reason_code") != "version_not_verified"
        settled = gate.decide(_profile(), facts, primary_assets=fixed, today=TODAY)
        hops = settled.record["reconcile"]["primary_assets"]
        assert [(h["asset"], h["version_not_affected"], h["version_verified"]) for h in hops] == [
            ("DC-02", True, False)
        ]
        assert (settled.outcome, settled.record["reason_code"]) == ("discarded", gate.VERSION_NOT_AFFECTED_CODE)
    held = gate.decide(_profile(), facts, primary_assets=unknown, today=TODAY)
    assert held.outcome == "to_validate"


def test_the_version_rule_is_bumped_so_the_held_backlog_is_decided_again() -> None:
    # #5238 bumped it again (version_not_affected); a later rule only moves it forward.
    assert gate.VERSION_RULE >= 4282


# 3. Updates are sightings ---------------------------------------------------------------------


def test_only_a_changed_gate_field_reads_as_a_change() -> None:
    stored = {"cvss_base_score": 7.5, "epss_score": 0.1, "event": "create", "message": "a"}
    assert not signals.gate_fields_changed(stored, {"event": "update", "message": "b"})
    assert not signals.gate_fields_changed(stored, {"cvss_base_score": 7.5})
    assert signals.gate_fields_changed(stored, {"cvss_base_score": 9.8})
    assert signals.gate_fields_changed(stored, {"cisa_kev": True})
    assert signals.gate_fields_changed(stored, {"cpe": ["cpe:2.3:o:microsoft:windows_server_2019"]})


def test_an_update_delivery_keeps_the_key_of_the_recorded_object() -> None:
    row = next(
        r for r in listeners.LISTENERS if r.trigger_path == "new_vulnerability" and "vulnerability" in r.object_types
    )
    data = {
        "type": "vulnerability",
        "id": "vulnerability--0001",
        "name": CVE,
        "extensions": {opencti.OPENCTI_EXTENSION: {"id": "internal-cve"}},
    }
    first = opencti.signal(row, {"type": "create", "data": data})
    again = opencti.signal(row, {"type": "update", "data": {**data, "x_opencti_cvss_base_score": 9.8}})
    assert first is not None and again is not None
    assert first["external_id"] == again["external_id"] == "internal-cve"
    key = signals.default_dedupe_key(row.trigger_path, "opencti", first["external_id"], row.subject_kind, first["ref"])
    assert key == signals.default_dedupe_key(
        row.trigger_path, "opencti", again["external_id"], row.subject_kind, again["ref"]
    )


# 5. A parked CVE is placed once its product is added ------------------------------------------


def test_a_cve_for_a_product_absent_from_the_inventory_is_placed_once_it_is_added() -> None:
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-55001",
        source_provider="opencti",
        evidence={"software": ["Acme Gateway 4.2"], "cvss": 9.8},
    )
    empty = pa.PrimaryAssetIndex(loaded=True, reachers=[])
    parked = gate.decide(_profile(), facts, primary_assets=empty, today=TODAY)
    assert parked.outcome == "to_validate"
    gateway = pa.Reacher(
        name="GW-01", keys={"gw-01"}, products={"acme gateway": "Acme Gateway"}, versioned={"Acme Gateway"}
    )
    gateway.versions = {"Acme Gateway": {"4.2"}}
    gateway.links.append((pa.Link(pa.primary_asset_key(SERVERS), "rule", ("used_by",)), "asset_group", "All"))
    added = pa.PrimaryAssetIndex(loaded=True, reachers=[gateway])
    placed = gate.decide(_profile(), facts, primary_assets=added, today=TODAY)
    assert placed.record["reconcile"]["primary_assets"]
    assert placed.outcome != "to_validate" or placed.record.get("reason_code") != "subject_unresolved"
