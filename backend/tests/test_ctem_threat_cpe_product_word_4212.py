# SPDX-License-Identifier: Apache-2.0

"""#4212: a CPE met by its product word alone, or naming no version, is no proof on a threat path.

A threat whose software list carries the Adobe I/O Events CPE (product part ``events``) reached an
npm package ``events`` 3.3.0 as ``match: cpe`` and opened relevant_threat cases; a version-less
VirtualBox CPE reached macOS devices running versions above the fix and set the case criticality.
A CPE is ``cpe`` only when the label names its vendor and product words, and a version-less CPE hop
no fixed version verified is presence: it sets no criticality on a threat path.
"""

from __future__ import annotations

from datetime import date

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 8)
CODE = "Source code"
LAPTOPS = "Laptops"
EVENTS_CPE = "cpe:2.3:a:adobe:i\\/o_events:*:*:*:*:*:*:*:*"
VBOX_CPE = "cpe:2.3:a:oracle:vm_virtualbox:*:*:*:*:*:*:*:*"
NGINX_CPE = "cpe:2.3:a:nginx:nginx:*:*:*:*:*:*:*:*"


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [
                {"name": CODE, "criticality": "critical"},
                {"name": LAPTOPS, "criticality": "high"},
            ],
        }
    )


def _reacher(
    name: str,
    labels: list[str],
    primary_asset: str,
    *,
    repository: bool = False,
    os_family: str = "",
    versions: dict[str, set[str]] | None = None,
) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={label.lower(): label for label in labels},
        repository=repository,
        os_family=os_family,
    )
    for label, found in (versions or {}).items():
        reacher.versioned.add(label)
        reacher.versions[label] = set(found)
    reacher.links.append((pa.Link(pa.primary_asset_key(primary_asset), "rule", ("used_by",)), "asset", name))
    return reacher


def _threat(*software: str, fixed_version: str = "") -> gate.SignalFacts:
    evidence: dict[str, object] = {"stix_type": "intrusion-set"}
    if fixed_version:
        evidence["fixed_version"] = fixed_version
    return gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="world",
        subject_kind="threat",
        subject_ref="APT-X",
        subject_label="APT-X",
        source_provider="opencti",
        evidence=evidence,
        threat_software=tuple(software),
        threat_lookup="read",
    )


def _primary_asset_sources(decision: gate.Decision) -> list[str]:
    scope = decision.record.get("scope") or {}
    return [s["name"] for s in scope.get("sources") or [] if s["from"] == "primary_asset"]


def test_the_match_kind_of_a_cpe_needs_its_vendor_and_product_words() -> None:
    assert pa.match_kind(EVENTS_CPE, "events") == "name"
    assert pa.match_kind(EVENTS_CPE, "Adobe I/O Events 1.2") == "cpe"
    assert pa.match_kind(VBOX_CPE, "Oracle VM VirtualBox") == "cpe"
    assert pa.match_kind("cpe:2.3:a:citrix:analytics:*", "analytics") == "name"
    assert pa.match_kind("cpe:2.3:a:nodejs:node.js:20.1.0", "Node.js 20.1.0") == "cpe"
    assert pa.match_kind("cpe:2.3:a:nginx:nginx:1.25.3", "nginx") == "cpe"
    assert pa.match_kind("cpe:2.3:a:*:openssl:3.0.1", "OpenSSL 3.0.1") == "cpe"


def test_an_npm_events_package_is_a_name_hop_and_goes_to_validation() -> None:
    index = pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[_reacher("org/web", ["events"], CODE, repository=True, versions={"events": {"3.3.0"}})],
    )
    decision = gate.decide(_profile(), _threat(EVENTS_CPE), primary_assets=index, today=TODAY)
    hops = decision.record["reconcile"]["primary_assets"]
    assert all(h["match"] == "name" for h in hops)
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reason_params"]["kind"] == "name_only_threat_reach"
    assert _primary_asset_sources(decision) == []


def test_a_label_naming_the_vendor_and_product_stays_a_cpe_hop() -> None:
    """``nginx`` names ``nginx:nginx`` (vendor equal to the product); version 1.25.3 is the CPE's."""
    index = pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[_reacher("SRV-1", ["nginx"], CODE, os_family="Linux", versions={"nginx": {"1.25.3"}})],
    )
    decision = gate.decide(
        _profile(), _threat(NGINX_CPE.replace(":*:", ":1.25.3:", 1)), primary_assets=index, today=TODAY
    )
    hops = decision.record["reconcile"]["primary_assets"]
    assert [h["match"] for h in hops] == ["cpe"]
    assert decision.record["scope"]["criticality"] == "critical"


def test_a_version_less_cpe_hop_sets_no_criticality_on_a_threat_path() -> None:
    index = pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[_reacher("SRV-1", ["nginx"], CODE, os_family="Linux", versions={"nginx": {"1.25.3"}})],
    )
    decision = gate.decide(_profile(), _threat(NGINX_CPE), primary_assets=index, today=TODAY)
    hops = decision.record["reconcile"]["primary_assets"]
    assert hops and all(h["match"] == "cpe" and not h["version_verified"] for h in hops)
    assert _primary_asset_sources(decision) == []
    assert decision.record["scope"]["name_only_hops"] == len(hops)
    assert decision.outcome != "case"


def test_a_version_less_virtualbox_cpe_sets_no_criticality() -> None:
    index = pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[_reacher("MAC-1", ["VirtualBox"], LAPTOPS, os_family="macOS", versions={"VirtualBox": {"7.2.6"}})],
    )
    decision = gate.decide(_profile(), _threat(VBOX_CPE), primary_assets=index, today=TODAY)
    hops = decision.record["reconcile"]["primary_assets"]
    assert hops and all(not h["version_verified"] for h in hops)
    assert _primary_asset_sources(decision) == []
    assert decision.outcome != "case"


def test_with_the_fix_known_only_a_version_below_it_is_verified() -> None:
    index = pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[
            _reacher("MAC-1", ["VirtualBox"], LAPTOPS, os_family="macOS", versions={"VirtualBox": {"7.2.6"}}),
            _reacher("MAC-2", ["VirtualBox"], LAPTOPS, os_family="macOS", versions={"VirtualBox": {"6.1.50"}}),
        ],
    )
    decision = gate.decide(_profile(), _threat(VBOX_CPE, fixed_version="7.0.16"), primary_assets=index, today=TODAY)
    hops = {h["asset"]: h for h in decision.record["reconcile"]["primary_assets"]}
    assert hops["MAC-1"]["version_verified"] is False
    assert hops["MAC-2"]["version_verified"] is True
    assert hops["MAC-2"]["version_basis"] == "below_fix"
    assert _primary_asset_sources(decision) == [LAPTOPS]


def test_only_a_version_less_unverified_cpe_hop_is_presence() -> None:
    hop = {"reference": VBOX_CPE, "match": "cpe", "version_verified": False}
    assert gate.threat_presence_hop(hop)
    assert not gate.name_only_hop(hop)
    assert not gate.threat_presence_hop({**hop, "version_verified": True})
    versioned = {"reference": "cpe:2.3:a:oracle:vm_virtualbox:7.0.10", "match": "cpe", "version_verified": False}
    assert not gate.threat_presence_hop(versioned)
