# SPDX-License-Identifier: Apache-2.0
"""The case header's relevance panel (#5355): factors, weights, qualifying rule and scorer, on fakes.

Acceptance tests 1 and 2 of #5355: a relevance record holding the analyst's factors serves them with
their fixed weights, the score is their weighted sum rounded half up (as ``ctem_relevance_score``
rounds it), the rule that qualified the threat is named (score at the bar, PIR at the PIR bar, or
exploited and exposed), and the scorer is the analyst agent with its run and time. Point 12: the
input-quality caveats (CVEs linked by a name match, a decisive PIR with empty policy fields) are
structured fields, never parsed from a note.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.builtin_agents import CTEM_RELEVANCE_WEIGHTS
from app.services.builtin_tools.ctem_relevance import weighted_score
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import relevance_record
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_relevance

_T0 = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)

#: The six factors read on the case of #5355 (their plain mean is 66.7; their weighted sum is 61.25).
_FACTORS = [
    {"name": "sector", "score": 70, "reason": "Targets technology companies."},
    {"name": "region", "score": 85, "reason": "Active in France and the United States."},
    {"name": "software", "score": 40, "reason": "One product of the inventory named in its reports."},
    {"name": "primary_assets", "score": 60, "reason": "Reaches identity systems."},
    {"name": "pir", "score": 75, "reason": "Ransomware PIR scores it 75."},
    {"name": "activity", "score": 70, "reason": "Three campaigns in the last 30 days."},
]
_SCORER = {
    "agent_id": "0f4c2a51-0000-4000-8000-000000000001",
    "agent_name": "Threat Relevance Analyst",
    "run_id": "7d1e9b30-0000-4000-8000-000000000002",
    "at": "2026-12-13T08:58:00+00:00",
}


def _row(kind: str, at: datetime, **over: Any) -> Any:
    base = {"kind": kind, "at": at, "reason": None, "evidence": None, "to_value": None, "from_value": None}
    base.update(over)
    return SimpleNamespace(**base)


def _served(**relevance: Any) -> dict[str, Any]:
    events = [
        _row("note", _T0, reason="Verdict scoping: unproven."),
        _row(case_relevance.RELEVANCE_KIND, _T0, evidence=json.dumps(relevance_record.relevance_record(relevance))),
    ]
    served = view_of.scoping_of(events)
    assert served is not None
    return served["relevance"]


def test_the_panel_serves_the_factors_with_their_fixed_weights_and_the_weighted_sum() -> None:
    """Acceptance 1: score = weighted sum, rounding stated, rule named, scorer with run and time."""
    panel = _served(
        score=61, bar=50, pir_score=75, pir_bar=75, relevant=True, factors=_FACTORS, rule="score_bar", scorer=_SCORER
    )
    assert [(f["name"], f["weight"]) for f in panel["factors"]] == list(CTEM_RELEVANCE_WEIGHTS.items())
    assert panel["factors"][0]["reason"] == "Targets technology companies."
    assert panel["weighted_sum"] == 61.2
    assert panel["rounding"] == "half_up"
    assert panel["sum_matches"] is True
    assert weighted_score(_FACTORS) == 61
    assert panel["rule"] == "score_bar"
    assert panel["rule_recorded"] is True
    assert panel["decisive"] == "software"
    assert panel["scorer"] == {
        "agent_id": _SCORER["agent_id"],
        "agent_name": "Threat Relevance Analyst",
        "run_id": _SCORER["run_id"],
        "at": "2026-12-13T08:58:00+00:00",
    }


def test_a_recorded_score_that_is_not_the_weighted_sum_is_flagged() -> None:
    panel = _served(score=67, bar=50, factors=_FACTORS, rule="score_bar", scorer=_SCORER)
    assert panel["weighted_sum"] == 61.2
    assert panel["sum_matches"] is False


def test_half_up_rounding_matches_the_finalize_step() -> None:
    """A sum of exactly .5 rounds up, as ``ctem_relevance_score`` rounds it, never to the even number."""
    factors = [{"name": name, "score": 0} for name in CTEM_RELEVANCE_WEIGHTS]
    factors[0] = {"name": "sector", "score": 70}  # 70 x 15 = 1050 over 100: 10.5
    assert weighted_score(factors) == 11
    panel = _served(score=11, bar=50, factors=factors, scorer=_SCORER)
    assert panel["weighted_sum"] == 10.5
    assert panel["sum_matches"] is True


def test_a_factor_left_out_of_the_sum_renormalises_over_the_applicable_weights() -> None:
    factors = [dict(f) for f in _FACTORS]
    factors[3] = {**factors[3], "applicable": False}
    expected = weighted_score(factors)
    panel = _served(score=expected, bar=50, factors=factors, scorer=_SCORER)
    assert panel["sum_matches"] is True
    assert [f["applicable"] for f in panel["factors"]].count(False) == 1


def test_the_pir_rule_qualifies_a_threat_under_the_bar() -> None:
    """Acceptance 2: pir_score >= pir_bar and score < bar: the PIR rule, the PIR the decisive factor."""
    panel = _served(score=46, bar=50, pir_score=75, pir_bar=75, relevant=True, factors=_FACTORS, rule="pir_bar")
    assert panel["rule"] == "pir_bar"
    assert panel["decisive"] == "pir"


def test_the_rule_is_derived_from_the_figures_when_the_record_has_none() -> None:
    assert _served(score=61, bar=50)["rule"] == "score_bar"
    derived = _served(score=46, bar=50, pir_score=80, pir_bar=75)
    assert derived["rule"] == "pir_bar"
    assert derived["rule_recorded"] is False
    assert _served(score=30, bar=50, pir_score=10, pir_bar=75)["rule"] is None


def test_the_exploited_and_exposed_rule_is_kept_as_recorded() -> None:
    panel = _served(score=30, bar=50, relevant=True, rule="exploited_exposed", factors=_FACTORS)
    assert panel["rule"] == "exploited_exposed"
    assert panel["decisive"] == "software"


def test_a_rule_the_figures_contradict_is_refused() -> None:
    for bad in (
        {"score": 40, "bar": 50, "rule": "score_bar"},
        {"score": 40, "bar": 50, "pir_score": 60, "pir_bar": 75, "rule": "pir_bar"},
        {"score": 40, "bar": 50, "rule": "pir_bar"},
        {"score": 60, "bar": 50, "rule": "gut_feeling"},
    ):
        with pytest.raises(rules.CaseRuleError):
            relevance_record.relevance_record(bad)


def test_the_factors_are_the_fixed_set_and_weights() -> None:
    for bad in (
        [],
        [{"name": "mood", "score": 50}],
        [{"name": "sector", "score": 50}, {"name": "sector", "score": 60}],
        [{"name": "sector", "score": 101}],
        [{"name": "sector", "score": 50, "weight": 40}],
        [{"name": "sector", "score": 50, "applicable": "yes"}],
    ):
        with pytest.raises(rules.CaseRuleError):
            relevance_record.relevance_record({"score": 50, "bar": 50, "factors": bad})
    record = relevance_record.relevance_record(
        {"score": 50, "bar": 50, "factors": [{"name": "sector", "score": 50, "weight": 15}]}
    )
    assert record["factors"][0]["weight"] == 15


def test_the_scorer_names_the_agent_with_its_run_and_time() -> None:
    with pytest.raises(rules.CaseRuleError):
        relevance_record.relevance_record({"score": 50, "bar": 50, "scorer": {"run_id": "r"}})
    with pytest.raises(rules.CaseRuleError):
        relevance_record.relevance_record({"score": 50, "bar": 50, "scorer": {"agent_name": "A", "at": "yesterday"}})
    record = relevance_record.relevance_record(
        {
            "score": 50,
            "bar": 50,
            "scorer": {"agent_name": "Threat Relevance Analyst", "at": "2026-12-13T09:58:00+01:00"},
        }
    )
    assert record["scorer"]["at"] == "2026-12-13T08:58:00+00:00"
    assert record["scorer"]["run_id"] is None


def test_a_record_without_factors_says_they_were_not_recorded() -> None:
    panel = _served(score=61, bar=50)
    assert panel["factors"] is None
    assert panel["weighted_sum"] is None
    assert panel["rounding"] is None
    assert panel["sum_matches"] is False
    assert panel["decisive"] is None
    assert panel["scorer"] is None
    assert panel["name_match_cves"] == []


def test_name_match_cves_are_structured_input_quality_caveats() -> None:
    """Point 12: CVEs a source linked by a name match alone, with the link's confidence."""
    panel = _served(score=61, bar=50, name_match_cves=[{"cve": "cve-2024-1234", "confidence": 50}])
    assert panel["name_match_cves"] == [{"cve": "CVE-2024-1234", "confidence": 50}]
    for bad in ([{"cve": "not a cve", "confidence": 50}], [{"cve": "CVE-2024-1234", "confidence": 150}], "CVE-1"):
        with pytest.raises(rules.CaseRuleError):
            relevance_record.relevance_record({"score": 50, "bar": 50, "name_match_cves": bad})


def test_the_decisive_pir_names_its_empty_policy_fields() -> None:
    """Point 12: the decisive PIR with an empty question, owner and cadence is flagged, never edited."""
    pir = SimpleNamespace(pir_id="pir--1", name="Ransomware", question="", owner=None, review_cadence="  ")
    assert view_of.pir_quality(pir) == {
        "id": "pir--1",
        "name": "Ransomware",
        "missing": ["question", "owner", "review_cadence"],
    }
    full = SimpleNamespace(pir_id="pir--2", name="Espionage", question="Who?", owner="CTI", review_cadence="monthly")
    assert view_of.pir_quality(full)["missing"] == []


@pytest.mark.asyncio
async def test_the_case_read_names_the_decisive_pir() -> None:
    pir = SimpleNamespace(pir_id="pir--1", name="Ransomware", question="", owner="CTI", review_cadence="")

    class _Result:
        def scalars(self) -> Any:
            return self

        def first(self) -> Any:
            return pir

    class _Db:
        async def execute(self, _statement: Any) -> Any:
            return _Result()

    body: dict[str, Any] = {"scoping": {"relevance": {"pir_id": "pir--1", "pir": None}}}
    await view_of.with_scoping_pir(_Db(), body)
    assert body["scoping"]["relevance"]["pir"] == {
        "id": "pir--1",
        "name": "Ransomware",
        "missing": ["question", "review_cadence"],
    }
    untouched: dict[str, Any] = {"scoping": {"relevance": {"pir_id": None, "pir": None}}}
    await view_of.with_scoping_pir(_Db(), untouched)
    assert untouched["scoping"]["relevance"]["pir"] is None
