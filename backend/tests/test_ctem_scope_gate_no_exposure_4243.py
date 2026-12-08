# SPDX-License-Identifier: Apache-2.0

"""A surface signal that records no exposure never opens a P1 or P2 case (#4243).

A ``surface_drift`` ``new_host`` with ``evidence.ports []`` (no port, no service, no CVE) reached a
critical primary asset through an inferred link and opened a P1 case with a 24 h SLA: the severity
read the scope criticality and the lens confidence only. It is now capped at P3, and the decision
record names the cap and the severity it would have had. A host answering on a port keeps the table.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.services import ctem_scope_gate as gate
from app.services import organization_context as oc

TODAY = date(2026, 12, 8)

#: Two lenses (outside, then inside): medium confidence, so a critical scope is 5 points, P1.
RELATED = [gate.RelatedSignal(id="s2", lens="inside", source_provider="openaev")]


def _profile() -> oc.OrganizationProfile:
    # The primary asset is reached by its group name only: an inferred link, as in the case seen.
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Customer SaaS", "criticality": "critical", "asset_names": ["DMZ"]}],
            "assets_exposure": [{"name": "tenant-7.example.com", "group": "DMZ", "internet_facing": "yes"}],
            "asset_groups": [{"name": "DMZ", "internet_facing": "yes"}],
        }
    )


def _drift(path: str = "surface_drift", detail: str = "new_host", **evidence: Any) -> gate.SignalFacts:
    base: dict[str, Any] = {
        "source": "attack_surface",
        "hostnames": ["tenant-7.example.com"],
        "ips": ["203.0.113.7"],
        "baseline": "absent",
        "detail": detail,
    }
    return gate.SignalFacts(
        trigger_path=path,
        lens="outside",
        subject_kind="asset",
        subject_ref="tenant-7.example.com",
        source_provider="attack_surface",
        evidence={**base, **evidence},
    )


def test_a_new_host_with_no_port_and_an_inferred_critical_link_is_capped_at_p3():
    decision = gate.decide(_profile(), _drift(ports=[]), related=RELATED, today=TODAY)
    assert decision.outcome == "case"
    assert decision.record["scope"]["criticality"] == "critical"
    assert decision.record["scope"]["primary_asset_basis"] == "inferred"
    assert decision.record["reconcile"]["confidence"] == "medium"
    assert decision.severity == "P3" and decision.record["severity"] == "P3"
    assert decision.record["sla_hours"] == 720
    assert decision.record["severity_capped_by"] == "no_exposure_recorded"
    assert decision.record["severity_uncapped"] == "P1"


def test_the_same_host_answering_on_a_port_keeps_the_table():
    decision = gate.decide(_profile(), _drift(ports=["443/tcp"]), related=RELATED, today=TODAY)
    assert decision.severity == "P1" and decision.record["sla_hours"] == 24
    assert "severity_capped_by" not in decision.record


def test_a_new_port_finding_keeps_the_table():
    facts = _drift(path="new_exposure", detail="port:8443/tcp", ports=[], new_port="8443/tcp")
    decision = gate.decide(_profile(), facts, related=RELATED, today=TODAY)
    assert decision.severity == "P1" and "severity_capped_by" not in decision.record


def test_a_named_cve_or_service_is_an_exposure():
    cve = gate.decide(_profile(), _drift(ports=[], cves=["CVE-2026-1234"]), related=RELATED, today=TODAY)
    assert "severity_capped_by" not in cve.record
    service = gate.decide(_profile(), _drift(ports=[], services=["ssh"]), related=RELATED, today=TODAY)
    assert service.severity == "P1" and "severity_capped_by" not in service.record


def test_evidence_that_records_no_ports_is_not_read_as_no_exposure():
    """A manual signal that never listed ports keeps the table: only a recorded empty list caps."""
    decision = gate.decide(_profile(), _drift(), related=RELATED, today=TODAY)
    assert decision.severity == "P1" and "severity_capped_by" not in decision.record


def test_other_paths_are_never_capped():
    assert not gate.records_no_exposure(_drift(path="proven_exploitable", ports=[]))
    assert gate.records_no_exposure(_drift(ports=[]))
    assert gate.records_no_exposure(_drift(path="new_exposure", detail="answers", ports=[" "]))


def test_a_p3_is_left_as_it_is():
    """One lens, a high scope: 3 points, P3 already; the record carries no cap."""
    profile = oc.parse_profile(
        {
            "primary_assets": [{"name": "Wiki", "criticality": "high", "asset_names": ["DMZ"]}],
            "assets_exposure": [{"name": "tenant-7.example.com", "group": "DMZ"}],
            "asset_groups": [{"name": "DMZ"}],
        }
    )
    decision = gate.decide(profile, _drift(ports=[]), today=TODAY)
    assert decision.severity == "P3" and "severity_capped_by" not in decision.record
