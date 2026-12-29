# SPDX-License-Identifier: Apache-2.0

"""#3162: one OpenCTI CVE related to N software versions is one signal, scoped and small.

- the listener keys a software ``has`` relationship on the CVE alone (#6301; (CVE, product family) before),
  its versions and product families merged;
- a hop says on what it verified the version (``exact``, ``range``, ``below_fix``...);
- a decision record keeps ten related signal ids and twenty hops, with their totals.
"""

from __future__ import annotations

import json
from typing import Any

from app.integrations.providers.opencti import deliveries as opencti
from app.services import ctem_primary_assets as pa
from app.services import ctem_scope_gate as gate
from app.services import ctem_signal_listeners as listeners
from app.services import ctem_signals as signals
from app.services.ctem.signals import listener

CVE = "CVE-2026-134401"
WORKSTATIONS = "Employee workstations"


def _relationship(version: str, n: int) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "target_ref": "vulnerability--0001",
            "extensions": {
                opencti.OPENCTI_EXTENSION: {
                    "id": f"internal-{n}",
                    "source_value": f"google chrome {version}",
                    "target_value": CVE,
                }
            },
        },
    }


def _row() -> listener.Listener:
    return next(
        r
        for r in listeners.LISTENERS
        if r.trigger_path == "new_vulnerability" and r.provider == "opencti" and "relationship:has" in r.object_types
    )


def test_software_family_drops_the_version() -> None:
    assert pa.software_family("google chrome 4.0.249.14") == "google chrome"
    assert pa.software_family("Google Chrome 107.0.5261.0") == "google chrome"
    assert pa.software_family("cpe:2.3:a:google:chrome:79.0:*:*:*:*:*:*:*") == "google chrome"
    assert pa.software_family("") == ""


def test_a_bracketed_repeat_of_the_version_is_dropped() -> None:
    # #3188: OpenCTI names the software with its version repeated in brackets.
    assert pa.software_family("google chrome 105.0.5176.1 (105.0.5176.1)") == "google chrome"
    assert pa.software_family("Google Chrome 6.0.460.0 (6.0.460.0)") == "google chrome"
    assert pa.software_family("google chrome [105.0.5176.1]") == "google chrome"
    assert pa.software_family("windows 11") == "windows 11"
    assert pa.software_family("Microsoft Edge (Chromium-based)") == "microsoft edge (chromium-based)"
    assert pa._name_tokens("google chrome 105.0.5176.1 (105.0.5176.1)") == ("google", "chrome")


def test_bracketed_versions_are_one_signal() -> None:
    keys: set[str] = set()
    for n, version in enumerate(("14.0.835.156", "78.0.3882.3", "6.0.460.0", "105.0.5176.1")):
        delivery = _relationship("0", n)
        delivery["data"]["extensions"][opencti.OPENCTI_EXTENSION]["source_value"] = (
            f"google chrome {version} ({version})"
        )
        fields = opencti.signal(_row(), delivery)
        assert fields is not None
        assert fields["evidence"]["software"] == ["google chrome"]
        keys.add(fields["dedupe_key"])
    assert len(keys) == 1


def test_a_delivery_without_the_cve_id_keys_on_the_vulnerability() -> None:
    # #3188: no target_value and a message without the CVE id: never the relationship's own key.
    keys: set[str] = set()
    for n in range(20):
        delivery = _relationship(f"{n}.0.{n}.1", n)
        del delivery["data"]["extensions"][opencti.OPENCTI_EXTENSION]["target_value"]
        delivery["_opencti_event"] = {"message": "creates a relation `has` from `google chrome` to `a vulnerability`"}
        fields = opencti.signal(_row(), delivery)
        assert fields is not None
        assert fields["evidence"]["software"] == ["google chrome"]
        assert f"internal-{n}" not in fields["dedupe_key"]
        assert fields["dedupe_key"] == "new_vulnerability:opencti:vulnerability--0001"
        keys.add(fields["dedupe_key"])
    assert len(keys) == 1


def test_two_thousand_versions_are_one_signal() -> None:
    keys: set[str] = set()
    versions: list[str] = []
    total: dict[str, Any] = {}
    for n in range(2000):
        fields = opencti.signal(_row(), _relationship(f"{n}.0.{n}.1", n))
        assert fields is not None
        assert fields["ref"] == CVE
        assert fields["evidence"]["software"] == ["google chrome"]
        keys.add(fields["dedupe_key"])
        total = signals.merge_evidence(total, fields["evidence"])
        versions = total[signals.SOFTWARE_VERSIONS_EVIDENCE]
    assert len(keys) == 1
    assert len(versions) == signals.SOFTWARE_VERSIONS_KEPT
    assert total[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 2000


def test_a_release_number_stays_in_the_family() -> None:
    # Review on #3167: a release names another product, never a version of one.
    assert pa.software_family("sharepoint server 2019") == "sharepoint server 2019"
    assert pa.software_family("Windows 11") == "windows 11"
    assert pa.software_family("google chrome v2") == "google chrome"
    keys: set[str] = set()
    for n, name in enumerate(("microsoft sharepoint server 2019", "microsoft sharepoint server 2016")):
        delivery = _relationship("0", n)
        delivery["data"]["extensions"][opencti.OPENCTI_EXTENSION]["source_value"] = name
        fields = opencti.signal(_row(), delivery)
        assert fields is not None
        assert fields["evidence"]["software"] == [name]
        keys.add(fields["dedupe_key"])
    # #6301: two releases are two products of one signal, never two signals.
    assert len(keys) == 1
    assert pa.version_basis("Microsoft SharePoint Server 2019", {"16.0.10337"}, "microsoft sharepoint server 2019") == (
        "release_named"
    )


def test_another_product_family_is_a_sighting_of_the_same_signal() -> None:
    # #6301: one signal per CVE; the other product joins its ``software`` evidence.
    chrome = opencti.signal(_row(), _relationship("4.0.249.14", 1))
    edge = _relationship("4.0.249.14", 2)
    edge["data"]["extensions"][opencti.OPENCTI_EXTENSION]["source_value"] = "microsoft edge 120.0"
    other = opencti.signal(_row(), edge)
    assert chrome and other and chrome["dedupe_key"] == other["dedupe_key"]
    merged = signals.merge_evidence(signals.merge_evidence({}, chrome["evidence"]), other["evidence"])
    assert merged["software"] == ["google chrome", "microsoft edge"]


def test_the_same_version_twice_counts_once() -> None:
    first = opencti.signal(_row(), _relationship("4.0.249.14", 1))
    assert first is not None
    merged = signals.merge_evidence({}, first["evidence"])
    merged = signals.merge_evidence(merged, first["evidence"])
    assert merged[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 1


def _device(name: str, version: str) -> pa.Reacher:
    label = "Google Chrome"
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={label.lower(): label},
        versioned={label},
        versions={label: {version}},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", name))
    return reacher


def test_a_hop_names_its_version_basis() -> None:
    assert pa.version_basis("Google Chrome", {"4.0.249.14"}, "google chrome 4.0.249.14") == "exact"
    assert pa.version_basis("Google Chrome", {"120.0"}, "Google Chrome < 130.0") == "range"
    # #3044 kept: an old exact reference nothing runs falls back to the fix, and says so.
    assert (
        pa.version_basis("Google Chrome", {"156.0"}, "google chrome 4.0.249.14", fixed_version="157.0") == "below_fix"
    )
    # A Chrome 158 laptop is not exposed to a "chrome 4.0" reference.
    assert pa.version_basis("Google Chrome", {"158.0"}, "google chrome 4.0.249.14", fixed_version="157.0") == ""
    assert pa.version_basis("Google Chrome", {"158.0"}, "google chrome 4.0.249.14") == ""


def test_reach_records_the_basis_and_leaves_a_newer_device_unverified() -> None:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_device("lapt-158", "158.0"), _device("lapt-4", "4.0.249.14")])
    hops = {h["asset"]: h for h in index.reach(["google chrome 4.0.249.14"])}
    by_through = {h["through"]: h for h in hops.values()}
    assert by_through["lapt-4"]["version_verified"] is True
    assert by_through["lapt-4"]["version_basis"] == "exact"
    assert by_through["lapt-158"]["version_verified"] is False
    assert by_through["lapt-158"]["version_basis"] is None


def test_kept_hops_caps_first_of_each_primary_asset() -> None:
    hops = [{"primary_asset_key": "a", "asset": f"d{n}"} for n in range(173)] + [
        {"primary_asset_key": "b", "asset": "x"}
    ]
    kept = gate._kept_hops(hops)
    assert len(kept) == gate.PRIMARY_ASSET_HOPS_KEPT
    assert {h["primary_asset_key"] for h in kept} == {"a", "b"}


def test_decision_record_stays_small() -> None:
    related = [
        gate.RelatedSignal(id=f"{n:036d}", lens="world", source_provider="opencti", verdict="") for n in range(100)
    ]
    hops = [
        {
            "primary_asset_key": "employee workstations",
            "software": "Google Chrome",
            "reference": "google chrome",
            "version_verified": False,
            "version_basis": None,
            "family_only": False,
            "match": "name",
            "asset": f"lapt-fili-{n:04d}",
            "through": f"lapt-fili-{n:04d}",
            "through_kind": "asset",
            "source": "rule",
            "roles": ["used_by"],
            "via": "",
        }
        for n in range(173)
    ]
    kept = [r.id for r in related[: gate.RELATED_SIGNALS_KEPT]]
    inputs = {
        "related_signals": kept,
        "related_signals_total": len(related),
        "context_signals": kept,
        "context_signals_total": len(related),
    }
    record = {"inputs": inputs, "reconcile": {"primary_assets": gate._kept_hops(hops), "primary_assets_total": 173}}
    assert len(json.dumps(record)) < 5000
