# SPDX-License-Identifier: Apache-2.0

"""#5889: a threat reached only by presence hops is decided on its primary-asset reach.

A ``relevant_threat`` signal whose primary-asset reach is made only of presence hops
(:func:`gate.threat_presence_hop`, #2780 / #4212) while a risk scenario on the same hosts sets
``scope.criticality`` skipped the hunt rule (#4968 / #5680) and the ``name_only_threat_reach``
validation, then failed ``min_primary_asset_criticality`` with a null value: watchlist. The two
rules now read the primary-asset reach (no primary asset proven, name-only hops present), not the
overall scope criticality, so more evidence never gives a worse outcome than none.
"""

from __future__ import annotations

from datetime import date

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

THREAT = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
TODAY = date(2026, 12, 16)
WORKSTATIONS = "Employee workstations"
HOST = "LAPTOP-1"


def _index(*, versioned: bool = False) -> pa.PrimaryAssetIndex:
    label = "Google Chrome 120.0.1" if versioned else "Safari"
    reacher = pa.Reacher(
        name=HOST,
        keys={HOST.lower()},
        products={label.lower(): label},
        repository=False,
        os_family="Windows" if versioned else "macOS",
    )
    if versioned:
        reacher.versioned.add(label)
        reacher.versions[label] = {"120.0.1"}
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", HOST))
    return pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "high"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )


def _scenarios() -> gate.ScenarioIndex:
    ref = gate.RiskScenarioRef(id="rs-1", name="Workstation compromise", criticality="high")
    # The scenario holds the reached host: by its name (a resolved asset) and by its OpenCRQ id (evidence).
    return gate.ScenarioIndex(
        connected=True, note="", by_asset_id={"crq-laptop-1": [ref]}, by_asset_name={HOST.lower(): [ref]}
    )


def _threat(dedupe: str, software: str = "Safari 0") -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="world",
        subject_kind="threat",
        subject_ref=THREAT,
        subject_label="APT-X",
        source_provider="opencti",
        source_external_id=THREAT,
        evidence={"stix_type": "intrusion-set", "opencrq_asset_ids": ["crq-laptop-1"]},
        threat_software=(software,),
        threat_lookup="read",
        dedupe_key=dedupe,
    )


def _decide(dedupe: str, *, versioned: bool = False) -> gate.Decision:
    software = "Google Chrome 120" if versioned else "Safari 0"
    return gate.decide(
        _profile(),
        _threat(dedupe, software),
        scenarios=_scenarios(),
        primary_assets=_index(versioned=versioned),
        today=TODAY,
    )


def test_a_hunted_threat_with_presence_reach_and_a_scenario_opens_its_hunt_case() -> None:
    decision = _decide(f"pir-desk:hunt:{THREAT}")
    assert decision.outcome == "case"
    assert decision.record["reason_code"] == gate.PIR_DESK_HUNT_CODE
    assert decision.record["reconcile"]["reach"] == "unproven"
    assert decision.severity == "P3"
    assert decision.record["scope"]["name_only_hops"] >= 1


def test_another_threat_with_presence_reach_and_a_scenario_goes_to_validation() -> None:
    decision = _decide(f"listener:{THREAT}")
    assert decision.record["scope"]["criticality"] == "high"
    assert decision.record["scope"]["name_only_hops"] >= 1
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reason_params"]["kind"] == "name_only_threat_reach"
    assert not any(c.get("rule") == "min_primary_asset_criticality" for c in decision.record["policy_checks"])


def test_a_version_verified_hop_still_passes_the_primary_asset_check() -> None:
    decision = _decide(f"listener:{THREAT}", versioned=True)
    assert "name_only_hops" not in decision.record["scope"]
    check = next(c for c in decision.record["policy_checks"] if c.get("rule") == "min_primary_asset_criticality")
    assert check["value"] == "high"
    assert check["passed"] is True
    assert decision.record.get("reason_code") != "primary_asset_below_policy"
