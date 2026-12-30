# SPDX-License-Identifier: Apache-2.0

"""A stage nobody tested has no score, and a tested stage that blocked nothing keeps its 0 (#7354)."""

from __future__ import annotations

import pytest

from app.integrations.providers.openaev import _common as openaev_common
from app.services.ctem.core import product_credentials
from app.services.ctem.core.scoring import SCORING_RULE, compute_posture, score_stage
from app.services.ctem.reporting import metrics_collector as collector
from app.services.ctem.reporting.scoring_rule import changed_on

_FAILED = [{"id": "FAILED", "value": 4}]
_RESULTS = [{"id": "SUCCESS", "value": 3}, {"id": "FAILED", "value": 1}]
_PENDING = [{"id": "PENDING", "value": 5}]


class _Resp:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _simulation(distribution):
    return {
        "exercise_id": "sim-1",
        "exercise_global_score": [
            {"type": "PREVENTION", "distribution": distribution},
            {"type": "DETECTION", "distribution": distribution},
        ],
    }


def _openaev(monkeypatch, *, recent=(), ever=None, coverage=(), unread=False):
    """An OpenAEV holding *recent* simulations in the window, *ever* in all, and *coverage* techniques."""

    async def fake_api(base_url, headers, method, path, action, *, json=None, params=None, client=None):
        if path == "/api/exercises/search":
            if unread:
                return None, "503"
            filters = ((json or {}).get("filterGroup") or {}).get("filters", [])
            if any(f["key"] == "exercise_start_date" for f in filters):
                return _Resp({"content": list(recent), "totalElements": len(recent)}), None
            return _Resp({"content": [], "totalElements": len(recent) if ever is None else ever}), None
        if path == "/api/attack_patterns/coverage":
            return _Resp(list(coverage)), None
        if path.endswith("/expectations-drift"):
            return _Resp({"drift_detected": False}), None
        if path in ("/api/domains", "/api/injector_contracts/domain-counts", "/api/kill_chain_phases"):
            return _Resp([]), None
        if path.startswith("/api/collectors"):
            return _Resp([]), None
        return _Resp({"content": [], "totalElements": 10}), None

    monkeypatch.setattr(openaev_common, "_api", fake_api)


async def _posture(monkeypatch, *, remediation=None):
    async def fake_opencti(base_url, headers, user_id, client):
        return {
            "scoping": {"scope_completeness_pct": 100.0},
            "discovery": {"threat_technique_tcodes": ["T1059", "T1003"], "detection_coverage_pct": 12.0},
            "prioritization": {"noncritical_share_pct": 80.0},
            "validation": {"detection_rule_coverage_pct": 9.0},
            "remediation": remediation or {"case_incidents": 0, "case_closure_pct": None},
        }

    async def fake_creds(db, user_id, provider):
        return "http://fake", {}

    monkeypatch.setattr(product_credentials, "user_creds", fake_creds)
    monkeypatch.setattr(
        collector,
        "_VERTICAL_COLLECTORS",
        {"cyber": [("opencti", fake_opencti), ("openaev", collector._collect_openaev)]},
    )
    facts, present = await collector.build_posture_for_user(None, "u1", "cyber")
    posture = compute_posture(facts, present, "cyber")
    return posture, {s["key"]: s for s in posture["stages"]}, facts


async def test_nothing_run_leaves_three_stages_not_measured(monkeypatch):
    _openaev(monkeypatch, recent=[], ever=0)
    posture, stages, facts = await _posture(monkeypatch)
    for key in ("discovery", "validation", "remediation"):
        assert stages[key]["score"] is None and stages[key]["covered"] is False
        assert stages[key]["not_measured"] == "no_simulation"
    assert posture["covered_stages"] == 2 and posture["total_stages"] == 5
    # Weights 0.15 and 0.25: the two measured stages alone.
    expected = (stages["scoping"]["score"] * 0.15 + stages["prioritization"]["score"] * 0.25) / 0.40
    assert posture["posture_score"] == round(expected)
    assert facts["discovery"]["untested_techniques"] == 2
    assert "threat_informed_coverage_pct" not in facts["discovery"]


async def test_a_simulation_that_blocked_nothing_is_a_real_zero(monkeypatch):
    _openaev(monkeypatch, recent=[_simulation(_FAILED)])
    posture, stages, facts = await _posture(monkeypatch)
    assert facts["validation"]["prevention_success_pct"] == 0 and facts["validation"]["detection_success_pct"] == 0
    for key in ("discovery", "validation", "remediation"):
        assert stages[key]["score"] == 0 and stages[key]["covered"] is True and stages[key]["not_measured"] is None
    assert posture["covered_stages"] == 5


async def test_simulations_with_results_score_as_before(monkeypatch):
    coverage = [{"attack_pattern_id": "a", "attack_pattern_external_id": "T1059", "prevention_success": 1}]
    _openaev(monkeypatch, recent=[_simulation(_RESULTS)], coverage=coverage)
    _, stages, _ = await _posture(monkeypatch)
    # One technique of ten exercised: 75 * 0.4 + 75 * 0.4 + 10 * 0.2.
    assert stages["validation"]["score"] == 62
    assert stages["discovery"]["score"] == 50
    assert stages["remediation"]["score"] == 75


async def test_older_simulations_only_are_no_result_in_this_period(monkeypatch):
    coverage = [{"attack_pattern_id": "a", "attack_pattern_external_id": "T1059", "prevention_success": 1}]
    _openaev(monkeypatch, recent=[], ever=3, coverage=coverage)
    _, stages, _ = await _posture(monkeypatch)
    assert stages["validation"]["score"] is None
    assert stages["validation"]["not_measured"] == "no_recent_result"
    # The technique coverage counts every simulation ever run: still measured.
    assert stages["discovery"]["score"] == 50 and stages["discovery"]["not_measured"] is None


@pytest.mark.parametrize(
    ("openaev", "reason"),
    [
        ({"recent": [_simulation(_PENDING)]}, "no_result"),
        ({"recent": [{"exercise_id": "sim-1", "exercise_global_score": []}]}, "no_result"),
        ({"unread": True}, "unread"),
    ],
)
async def test_every_other_reason_is_named(monkeypatch, openaev, reason):
    _openaev(monkeypatch, **openaev)
    _, stages, _ = await _posture(monkeypatch)
    assert stages["validation"]["not_measured"] == reason and stages["validation"]["score"] is None


async def test_remediation_keeps_the_signals_that_need_no_simulation(monkeypatch):
    _openaev(monkeypatch, recent=[], ever=0)
    _, stages, _ = await _posture(
        monkeypatch, remediation={"case_closure_pct": 60.0, "playbook_automation_pct": 40.0}
    )
    assert stages["remediation"]["score"] == 50 and stages["remediation"]["not_measured"] is None


def test_fraud_validation_falls_back_to_the_confirmed_share():
    facts = {"simulation_gap": "no_simulation", "prevention_success_pct": None, "confirmed_pct": 30.0}
    stage = score_stage("validation", facts, {"opencti", "openaev"}, "fraud")
    assert stage["score"] == 30 and stage["not_measured"] is None
    # A fraud Remediation never reads a simulation: an empty takedown queue is not "not measured".
    empty = score_stage("remediation", {"simulation_gap": "no_simulation", "takedown_cases": 0}, {"opencti"}, "fraud")
    assert empty["not_measured"] is None and empty["covered"] is True


_BEFORE = {"validation": {"score": 0, "prevention_success_pct": 0.0}, "scoping": {"score": 70}}
_AFTER = {"validation": {"score": None, "scoring_rule": SCORING_RULE}, "scoping": {"score": 70}}
_SAME = {
    "validation": {"score": 0, "prevention_success_pct": 0.0, "scoring_rule": SCORING_RULE},
    "scoping": {"score": 70, "scoring_rule": SCORING_RULE},
}


def test_the_trend_names_the_day_the_rule_moved_the_scores():
    days = [("2026-12-28", _BEFORE), ("2026-12-29", None), ("2026-12-30", _AFTER), ("2026-12-31", _AFTER)]
    assert changed_on(days) == "2026-12-30"


def test_no_day_is_named_when_the_rule_moved_nothing():
    assert changed_on([("2026-12-28", _BEFORE), ("2026-12-30", _SAME)]) is None
    assert changed_on([("2026-12-30", _AFTER), ("2026-12-31", _AFTER)]) is None
    assert changed_on([]) is None
