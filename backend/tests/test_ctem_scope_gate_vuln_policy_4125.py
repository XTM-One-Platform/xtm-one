# SPDX-License-Identifier: Apache-2.0

"""The scope gate weighs the vulnerability itself on a code flaw or a new vulnerability (#4125).

Every Dependabot alert of every repository opened a case: the repositories reach a critical
primary asset through an inferred (rule) link, and the gate weighed that asset alone. A low
severity alert, or one in a development dependency, now lands on the watchlist with a reason
that names the failed rule; KEV, a critical flaw and an EPSS at the policy minimum still open
a case, whatever the asset's link basis.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any

from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

TODAY = date(2026, 12, 7)


def _profile(**policy) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [
                {"name": "Product source code", "criticality": "critical", "asset_names": ["filigran/portal"]}
            ],
            "assets_exposure": [{"name": "filigran/portal", "source": "github", "external_id": "991"}],
            "prioritization_policy": policy,
        }
    )


def _alert(path: str = "code_flaw", **evidence: Any) -> gate.SignalFacts:
    base = {"assets": ["991"], "affected_package": "minimatch", "event": "dependabot_alert.created"}
    return gate.SignalFacts(
        trigger_path=path,
        lens="inside",
        subject_kind="code",
        subject_ref="minimatch",
        source_provider="github",
        source_external_id="7",
        evidence={**base, **evidence},
    )


def _check(decision, rule):
    return next((c for c in decision.record["policy_checks"] if c["rule"] == rule), None)


def test_the_policy_defaults_name_a_high_floor_and_watch_dev_dependencies():
    policy = oc.PrioritizationPolicy()
    assert policy.vulnerability_severity_min == "high"
    assert policy.dev_dependency == "watchlist"
    assert "prioritization_policy.vulnerability_severity_min" in oc.POLICY_SETTABLE_PATHS
    assert "prioritization_policy.dev_dependency" in oc.POLICY_SETTABLE_PATHS


def test_a_low_alert_on_a_critical_repository_goes_to_the_watchlist_with_the_floor_named():
    decision = gate.decide(_profile(), _alert(severity="low", scope="runtime"), today=TODAY)
    assert decision.outcome == "watchlist"
    assert decision.record["reason_code"] == "below_severity_floor"
    assert decision.record["reason_params"] == {"severity": "low", "minimum": "high"}
    assert decision.reason == "severity low below the policy floor high"
    assert _check(decision, "vulnerability_severity_min") == {
        "rule": "vulnerability_severity_min",
        "value": "low",
        "threshold": "high",
        "passed": False,
        "source": "source",
    }


def test_a_medium_alert_goes_to_the_watchlist_and_moderate_reads_as_medium():
    for word in ("medium", "moderate"):
        decision = gate.decide(_profile(), _alert(severity=word), today=TODAY)
        assert decision.outcome == "watchlist", word
        assert decision.record["reason_params"]["severity"] == "medium"


def test_a_high_and_a_critical_alert_open_a_case():
    for word in ("high", "critical"):
        decision = gate.decide(_profile(), _alert(severity=word, scope="runtime"), today=TODAY)
        assert decision.outcome == "case", word
        assert _check(decision, "vulnerability_severity_min")["passed"] is True


def test_a_kev_alert_opens_a_case_whatever_its_severity_and_scope():
    decision = gate.decide(_profile(), _alert(severity="low", scope="development", kev=True), today=TODAY)
    assert decision.outcome == "case"
    assert _check(decision, "dev_dependency")["note"] == "known exploited"
    assert _check(decision, "vulnerability_severity_min")["note"] == "known exploited"
    off = gate.decide(_profile(kev_always_in=False), _alert(severity="low", kev=True), today=TODAY)
    assert off.outcome == "watchlist"


def test_a_development_dependency_is_watched_unless_critical():
    decision = gate.decide(_profile(), _alert(severity="high", scope="development"), today=TODAY)
    assert decision.outcome == "watchlist"
    assert decision.record["reason_code"] == "dev_dependency"
    assert decision.record["reason_params"] == {"scope": "development"}
    assert _check(decision, "dev_dependency") == {
        "rule": "dev_dependency",
        "value": "development",
        "threshold": "runtime",
        "passed": False,
    }
    critical = gate.decide(_profile(), _alert(severity="critical", scope="development"), today=TODAY)
    assert critical.outcome == "case"
    weighed = gate.decide(_profile(dev_dependency="case"), _alert(severity="high", scope="development"), today=TODAY)
    assert weighed.outcome == "case" and _check(weighed, "dev_dependency") is None


def test_an_epss_at_the_policy_minimum_lifts_a_low_flaw():
    decision = gate.decide(_profile(epss_min=0.05), _alert(severity="low", epss=0.2, cvss=3.1), today=TODAY)
    assert decision.outcome == "case"
    assert _check(decision, "vulnerability_severity_min")["note"] == "EPSS 0.2 at or above 0.05"
    below = gate.decide(_profile(epss_min=0.05), _alert(severity="low", epss=0.00277, cvss=4.4), today=TODAY)
    assert below.outcome == "watchlist" and below.record["reason_code"] == "below_severity_floor"
    # With the advisory CVE named, the EPSS minimum is weighed first and names the score.
    scored = _alert(severity="low", epss=0.00277, cvss=4.4, cve_id="CVE-2026-141514")
    named = gate.decide(_profile(epss_min=0.05), scored, today=TODAY)
    assert named.outcome == "watchlist" and named.record["reason_code"] == "score_below_policy"


def test_the_cvss_gives_the_severity_when_the_source_names_none():
    decision = gate.decide(_profile(), _alert(cvss_base_score=4.4), today=TODAY)
    assert decision.outcome == "watchlist"
    assert _check(decision, "vulnerability_severity_min")["source"] == "cvss"
    assert decision.record["reason_params"]["severity"] == "medium"
    assert gate.decide(_profile(), _alert(cvss_base_score=9.8), today=TODAY).outcome == "case"


def test_no_severity_read_is_not_held_by_the_floor_and_says_so():
    decision = gate.decide(_profile(), _alert(), today=TODAY)
    assert decision.outcome == "case"
    check = _check(decision, "vulnerability_severity_min")
    assert check["passed"] is True and check["note"] == "no severity read" and check["value"] is None


def test_an_empty_floor_turns_the_check_off():
    decision = gate.decide(_profile(vulnerability_severity_min=""), _alert(severity="low"), today=TODAY)
    assert decision.outcome == "case" and _check(decision, "vulnerability_severity_min") is None


def test_the_asset_basis_does_not_lift_a_low_flaw_inferred_or_proven():
    """The floor weighs the flaw, never the asset: a critical primary asset, inferred or proven, changes nothing."""
    low = _alert(severity="low")
    for basis in ("inferred", "proven"):
        decision = gate.decide(_profile(), low, today=TODAY)
        assert decision.record["scope"]["criticality"] == "critical", basis
        assert decision.record["reason_code"] == "below_severity_floor", basis
    high = gate.decide(_profile(), _alert(severity="high"), today=TODAY)
    assert high.outcome == "case" and high.record["scope"]["primary_asset_basis"] in ("inferred", "proven")


def test_a_proven_exposure_is_not_held_by_the_flaw_checks():
    related = [gate.RelatedSignal(id="s2", lens="inside", source_provider="openaev", verdict="exploitable")]
    decision = gate.decide(_profile(), _alert(severity="low", scope="development"), related=related, today=TODAY)
    assert decision.record["reconcile"]["proven"] is True
    assert _check(decision, "vulnerability_severity_min") is None


def test_other_paths_are_not_weighed_on_a_severity():
    facts = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref="filigran/portal",
        source_provider="manual",
        evidence={"assets": ["991"], "severity": "low"},
    )
    decision = gate.decide(_profile(), facts, today=TODAY)
    assert decision.outcome == "case" and _check(decision, "vulnerability_severity_min") is None


def test_a_dependabot_cve_id_is_scored_without_being_read_out_of_the_label():
    facts = _alert(severity="high", cve_id="cve-2026-141514", display_label=True)
    assert gate.signal_cve_ids(facts.subject_ref, "CVE-2026-141514: minimatch in portal", facts.evidence) == []
    assert gate.score_cve_ids(facts) == ["CVE-2026-141514"]
    profile = _profile(epss_min=0.05)
    assert store._needs_scores(profile, facts) == ["CVE-2026-141514"]
    decision = gate.decide(profile, facts, today=TODAY)
    assert decision.record["inputs"]["score_cves"] == ["CVE-2026-141514"]
    # No EPSS read anywhere: missing_score "hold" keeps it for validation, never a silent pass.
    assert decision.outcome == "watchlist" and decision.record["reason_code"] == "score_missing"


def test_the_twelve_dependabot_shapes_of_7_dec_2026_regate_per_policy():
    """The shapes of the alerts that all opened a case on 6-7 Dec 2026, under the default policy."""
    shapes = {
        ("low", "runtime"): "below_severity_floor",
        ("low", "development"): "dev_dependency",
        ("medium", "runtime"): "below_severity_floor",
        ("moderate", "development"): "dev_dependency",
        ("high", "development"): "dev_dependency",
        ("high", "runtime"): "in_scope",
        ("critical", "development"): "in_scope",
    }
    for (severity, scope), code in shapes.items():
        decision = gate.decide(_profile(), _alert(severity=severity, scope=scope), today=TODAY)
        assert decision.record["reason_code"] == code, (severity, scope)


def test_the_default_policy_reads_kev_and_cvss_for_a_dependabot_alert_without_a_score_minimum() -> None:
    """Review of #4127: no ``cvss_min`` nor ``epss_min``, the floor and the scope check still need KEV."""
    facts = _alert(severity="medium", scope="runtime", cve_id="CVE-2026-141514")
    assert store._needs_scores(_profile(), facts) == ["CVE-2026-141514"]
    assert store._needs_scores(_profile(vulnerability_severity_min=""), facts) == ["CVE-2026-141514"]


def test_no_score_is_read_when_nothing_weighs_it() -> None:
    facts = _alert(severity="medium", scope="runtime", cve_id="CVE-2026-141514")
    off = _profile(vulnerability_severity_min="", dev_dependency="case")
    assert store._needs_scores(off, facts) == []
    exposure = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref="CVE-2026-141514",
        source_provider="manual",
        evidence={"assets": ["991"]},
    )
    assert store._needs_scores(_profile(), exposure) == []


def test_a_kev_read_from_opencti_lifts_a_medium_or_dev_alert_into_a_case() -> None:
    for scope in ("runtime", "development"):
        facts = _alert(severity="medium", scope=scope, cve_id="CVE-2026-141514")
        assert gate.decide(_profile(), facts, today=TODAY).outcome == "watchlist"
        scored = replace(facts, cve_kev=True)
        assert gate.decide(_profile(), scored, today=TODAY).outcome == "case", scope


def test_a_cvss_read_from_opencti_sets_the_band_when_the_alert_names_no_severity() -> None:
    facts = _alert(scope="runtime", cve_id="CVE-2026-141514")
    decision = gate.decide(_profile(), replace(facts, cve_cvss=4.3), today=TODAY)
    assert decision.record["reason_code"] == "below_severity_floor"
    assert gate.decide(_profile(), replace(facts, cve_cvss=8.1), today=TODAY).outcome == "case"
