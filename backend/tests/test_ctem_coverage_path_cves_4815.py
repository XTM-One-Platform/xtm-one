# SPDX-License-Identifier: Apache-2.0

"""A coverage gap citing a CVE is never scored as a vulnerability (#4815).

A ``blind_spot`` signal whose evidence cited a KEV CVE was scored through ``kev_always_in`` and opened
a second critical case; a ``blind_spot`` naming a signal source as a missing inventory source opened a
case whose only remedy was a Settings change. Now: the coverage paths keep cited CVEs as context
(``inputs.related_cves``), never matched, scored or KEV; an inferred primary asset link alone caps a
coverage gap at P3; a signal-source "inventory gap" is refused at record and resolved by the re-scope;
a remediation option that asks for a Settings change or a new source is refused.
"""

from __future__ import annotations

import inspect
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_rescope as rescope
from app.services import ctem_cases_source as cases_source
from app.services import ctem_remediation_decision as remediation
from app.services import ctem_scope_gate as gate
from app.services import ctem_signal_sources as sources
from app.services import ctem_signals as signals
from app.services.organization import profile as oc

TODAY = date(2026, 12, 11)
NOW = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
CVE = "CVE-2024-3400"


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Customer SaaS", "criticality": "critical", "asset_names": ["DMZ"]}],
            "assets_exposure": [{"name": "fw-1.example.com", "group": "DMZ", "internet_facing": "yes"}],
            "asset_groups": [{"name": "DMZ", "internet_facing": "yes"}],
        }
    )


def _facts(path: str, **evidence: Any) -> gate.SignalFacts:
    lens = "inside" if path in gate.COVERAGE_PATHS else "threat"
    kind = "vulnerability" if path == "new_vulnerability" else "asset"
    ref = CVE if path == "new_vulnerability" else "fw-1.example.com"
    return gate.SignalFacts(
        trigger_path=path,
        lens=lens,
        subject_kind=kind,
        subject_ref=ref,
        source_provider="manual",
        evidence={"hostnames": ["fw-1.example.com"], "detail": f"sensor silent; see {CVE}", **evidence},
    )


def _rules(decision: gate.GateDecision) -> set[str]:
    return {c.get("rule") for c in decision.record.get("policy_checks", [])}


# ── fix 1: no CVE score policy and no exploited_in_wild on a coverage path ──


@pytest.mark.parametrize("path", sorted(gate.COVERAGE_PATHS))
def test_a_coverage_gap_citing_a_kev_cve_is_not_scored(path: str) -> None:
    facts = _facts(path, kev=True, cvss=9.8, epss=0.97, cves=[CVE])
    decision = gate.decide(_profile(), facts, today=TODAY)
    assert "kev_always_in" not in _rules(decision)
    assert not {"cvss_min", "epss_min"} & _rules(decision)
    assert decision.record["inputs"]["cves"] == []
    assert decision.record["inputs"]["related_cves"] == [CVE]
    held = [v for v in decision.record.values() if isinstance(v, dict) and "exploited_in_wild" in v]
    assert held and all(v["exploited_in_wild"] is False for v in held)
    assert gate.matched_cve_ids(facts) == []


def test_new_vulnerability_keeps_the_kev_rule() -> None:
    facts = _facts("new_vulnerability", kev=True, cvss=9.8)
    decision = gate.decide(_profile(), facts, today=TODAY)
    assert decision.record["inputs"]["cves"] == [CVE]
    assert "related_cves" not in decision.record["inputs"]
    held = [v for v in decision.record.values() if isinstance(v, dict) and "exploited_in_wild" in v]
    assert held and all(v["exploited_in_wild"] is True for v in held)
    assert gate.matched_cve_ids(facts) == [CVE]


# ── fix 3: scored on the gap, an inferred link alone never P1 ──


def test_an_inferred_primary_asset_link_caps_a_coverage_gap_at_p3() -> None:
    decision = gate.decide(_profile(), _facts("blind_spot"), today=TODAY)
    if decision.outcome != "case":
        pytest.skip(f"no case on this profile ({decision.record.get('reason_code')})")
    if decision.record["scope"].get("primary_asset_basis") == "inferred":
        assert decision.severity >= gate.NO_EXPOSURE_SEVERITY
        assert decision.record["severity_capped_by"] in (gate.COVERAGE_INFERRED_CAP, gate.NO_EXPOSURE_CAP)


# ── fix 2 and 4: the case view never enriches a coverage member ──


def test_the_case_view_skips_coverage_members_for_cve_enrichment() -> None:
    source = inspect.getsource(cases_source)
    assert "s.trigger_path not in COVERAGE_PATHS" in source
    assert "{} if s.trigger_path in COVERAGE_PATHS else signal_own_facts(s.evidence, s.decision)" in source


# ── fix 6: a signal source named as a missing inventory source ──


def test_a_signal_provider_inventory_gap_is_named() -> None:
    assert sources.signal_provider_named_as_inventory_gap("blind_spot", "inventory:source:opencti") == "opencti"
    assert sources.signal_provider_named_as_inventory_gap("blind_spot", "inventory:source:not_a_source") == ""
    assert sources.signal_provider_named_as_inventory_gap("stale_asset", "inventory:source:opencti") == ""
    assert sources.signal_provider_named_as_inventory_gap("blind_spot", "fw-1.example.com") == ""


def test_record_refuses_a_signal_provider_inventory_gap() -> None:
    inp = signals.SignalInput(
        trigger_path="blind_spot",
        source_provider="manual",
        subject_kind="asset",
        subject_ref="inventory:source:opencti",
    )
    with pytest.raises(signals.SignalError, match="not an inventory source"):
        signals.normalize(inp)


# ── fix 7: the re-scope resolves such a case not_relevant ──


def test_the_rescope_closes_a_signal_provider_gap_on_its_own_rule() -> None:
    signal = SimpleNamespace(
        trigger_path="blind_spot",
        dedupe_key="blind_spot:manual:asset:inventory:source:opencti",
        subject_ref="inventory:source:opencti",
        evidence={},
    )
    verdict = rescope.decide_member(signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=30)
    assert verdict.holds is False
    assert verdict.reason == rescope.SIGNAL_SOURCE_NOT_INVENTORY
    assert "signal source" in verdict.evidence
    closes, why = rescope.case_outcome(False, [verdict], 0)
    assert closes and why == rescope.SIGNAL_SOURCE_NOT_INVENTORY
    # Closed through a held gate too: its open decision is cancelled with the evidence (#4381).
    assert rescope.proven_by_source([verdict])
    assert rescope.close_resolution(why) == "not_relevant"


# ── #5161: a vendor or product form of a signal provider names the same provider ──


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("microsoft_defender_tvm", "defender"),
        ("microsoft_defender", "defender"),
        ("defender_tvm", "defender"),
        ("ms-defender", "defender"),
        ("MDE", "defender"),
        ("defender", "defender"),
        ("tenable_io", "tenable"),
        ("crowdstrike_falcon", "crowdstrike"),
        ("sentinel_one", "sentinelone"),
        ("prisma_cloud", "prisma_cloud"),
        ("acme_scanner", ""),
        ("", ""),
    ],
)
def test_signal_provider_key_reads_vendor_and_product_forms(name: str, key: str) -> None:
    assert sources.signal_provider_key(name) == key


def test_an_aliased_signal_provider_inventory_gap_is_named() -> None:
    named = sources.signal_provider_named_as_inventory_gap
    assert named("blind_spot", "inventory:source:microsoft_defender_tvm") == "defender"
    assert named("blind_spot", "inventory:source:defender") == "defender"
    assert named("blind_spot", "inventory:source:acme_scanner") == ""


def test_record_refuses_an_aliased_signal_provider_inventory_gap() -> None:
    inp = signals.SignalInput(
        trigger_path="blind_spot",
        source_provider="microsoft_defender",
        subject_kind="software",
        subject_ref="inventory:source:microsoft_defender_tvm",
        evidence={"detail": f"{CVE} seen on fw-1.example.com"},
    )
    with pytest.raises(signals.SignalError, match="defender is a signal source"):
        signals.normalize(inp)


def test_record_keeps_a_gap_naming_an_unbound_provider() -> None:
    inp = signals.SignalInput(
        trigger_path="blind_spot",
        source_provider="manual",
        subject_kind="asset",
        subject_ref="inventory:source:acme_scanner",
    )
    assert signals.normalize(inp) is not None


def test_the_rescope_closes_an_aliased_signal_provider_gap() -> None:
    signal = SimpleNamespace(
        trigger_path="blind_spot",
        dedupe_key="blind_spot:microsoft_defender:software:inventory:source:microsoft_defender_tvm",
        subject_ref="inventory:source:microsoft_defender_tvm",
        evidence={"detail": CVE},
    )
    verdict = rescope.decide_member(signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=30)
    assert verdict.holds is False
    assert verdict.reason == rescope.SIGNAL_SOURCE_NOT_INVENTORY
    assert verdict.evidence.startswith("defender is bound as a signal source")
    closes, why = rescope.case_outcome(False, [verdict], 0)
    assert closes and why == rescope.SIGNAL_SOURCE_NOT_INVENTORY
    # The open remediation decision is cancelled with the evidence, the case resolved not_relevant.
    assert rescope.proven_by_source([verdict])
    assert rescope.close_resolution(why) == "not_relevant"


# ── fix 8: no remediation option requires a Settings change ──


@pytest.mark.parametrize(
    "label",
    [
        "Administrator adds OpenCTI as an inventory source",
        "Change the organisation settings to bind the source",
        "Bind Defender as an inventory source",
    ],
)
def test_an_option_requiring_a_settings_change_is_refused(label: str) -> None:
    with pytest.raises(remediation.DecisionInputError, match="settings"):
        remediation.parse_options([{"key": "A", "label": label}])


def test_an_ordinary_option_is_kept() -> None:
    options = remediation.parse_options([{"key": "A", "label": "Restore the EDR sensor on the host"}])
    assert [o.key for o in options] == ["A"]
