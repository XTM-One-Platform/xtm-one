# SPDX-License-Identifier: Apache-2.0

"""#6008: a threat whose own software list names a typed product is still read on its hops.

A ``relevant_threat`` signal reached inventory software by rule (``vendor_product`` / ``name`` hops)
with no hop ``version_verified``, but its OpenCTI software list named ``Office``, a product the
profile types: ``resolution.products`` held it, ``name_only_reach`` answered False (the typed-product
exception of #2628 / #2685, written for CVE signals) and the #3198 rule never fired, so a P3 case
opened on an inferred primary asset. On a threat path the typed product comes from the threat, not
from the inventory: the hops' ``version_verified`` flags decide (:func:`gate.threat_unverified_reach`).
"""

from __future__ import annotations

from datetime import date

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

THREAT = "6008a1b2-c3d4-4e5f-8a7b-9c0d1e2f3a4b"
TODAY = date(2026, 12, 17)
WORKSTATIONS = "Employee workstations"
SOFTWARE = ("Microsoft Equation Editor", "Office", "Microsoft Office")


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "high"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
            "software": [{"product": "Office", "vendor": "Microsoft"}],
        }
    )


def _index(*, versioned: bool = False) -> pa.PrimaryAssetIndex:
    label = "Microsoft Office 16.0.1" if versioned else "Microsoft Office"
    reacher = pa.Reacher(
        name="LAPTOP-1",
        keys={"laptop-1"},
        products={label.lower(): label},
        repository=False,
        os_family="Windows",
    )
    if versioned:
        reacher.versioned.add(label)
        reacher.versions[label] = {"16.0.1"}
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", "LAPTOP-1"))
    return pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])


def _threat(dedupe: str, software: tuple[str, ...] = SOFTWARE) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="world",
        subject_kind="threat",
        subject_ref=THREAT,
        subject_label="APT-X",
        source_provider="opencti",
        source_external_id=THREAT,
        evidence={"stix_type": "intrusion-set"},
        threat_software=software,
        threat_lookup="read",
        dedupe_key=dedupe,
    )


def _decide(dedupe: str = f"listener:{THREAT}", *, versioned: bool = False) -> gate.Decision:
    software = (*SOFTWARE[:-1], "Microsoft Office 16.0.1") if versioned else SOFTWARE
    return gate.decide(_profile(), _threat(dedupe, software), primary_assets=_index(versioned=versioned), today=TODAY)


def test_the_reproduction_names_a_typed_product_and_no_verified_hop() -> None:
    decision = _decide()
    reconcile = decision.record["reconcile"]
    assert any(not pa.is_family_word(p) for p in reconcile["products"])
    hops = reconcile["primary_assets"]
    assert hops and not any(h.get("version_verified") for h in hops)


def test_a_typed_product_threat_with_no_verified_hop_goes_to_validation() -> None:
    decision = _decide()
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reason_params"]["kind"] == "unverified_threat_reach"
    assert decision.severity is None


def test_one_verified_hop_keeps_the_case() -> None:
    decision = _decide(versioned=True)
    hops = decision.record["reconcile"]["primary_assets"]
    assert any(h.get("version_verified") for h in hops)
    assert decision.record.get("reason_code") != "version_not_verified"
    assert decision.outcome == "case"


def test_a_hunted_threat_still_opens_its_hunt_case() -> None:
    decision = _decide(f"pir-desk:hunt:{THREAT}")
    assert decision.outcome == "case"
    assert decision.record["reason_code"] == gate.PIR_DESK_HUNT_CODE
    assert decision.severity == "P3"


def test_the_helper_reads_threat_paths_only() -> None:
    resolution = gate.resolve(_profile(), _threat(f"listener:{THREAT}"), _index())
    assert gate.threat_unverified_reach(_threat(f"listener:{THREAT}"), resolution)
    cve = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-6008",
        source_provider="opencti",
        evidence={"software": list(SOFTWARE), "cvss": 9.8},
    )
    assert not gate.threat_unverified_reach(cve, resolution)
