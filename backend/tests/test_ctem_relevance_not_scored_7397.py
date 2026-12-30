# SPDX-License-Identifier: Apache-2.0
"""A threat whose factors are empty, missing or unreadable was not scored, which is not a score of 0 (#7397).

The analyst sometimes returns ``"factors": []``. The finalize step read it as a score of 0, turned a relevant
threat not relevant, and marked it settled below the bar, so nothing held an agent's close of its case. It now
keeps the submitted ``score`` and ``relevant``, still runs the checks that need no score, never settles the
threat, and says in ``reason`` to score it again.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services.builtin_tools import ctem_relevance as cr
from app.services.ctem.cases import cases as rules

_ORCHESTRATOR = (
    Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"
).read_text()

_ABSENT = object()
_UNREADABLE = pytest.mark.parametrize(
    "factors",
    [[], None, _ABSENT, "x", [{"name": "sector", "score": 140}], [{"name": "unknown", "score": 10}]],
    ids=["empty", "null", "absent", "not-a-list", "score-out-of-range", "unknown-name"],
)
_CONFIRMED_READS = [
    {"product": "FortiOS", "source": "inventory", "result": "confirmed", "pointer": "asset a1 7.0.1"},
    {"product": "FortiOS", "source": "discovery", "result": "none"},
]
_CLEAN_READS = [
    {"product": "FortiOS", "source": "inventory", "result": "none"},
    {"product": "FortiOS", "source": "discovery", "result": "none"},
]


def _threat(factors: Any, relevant: Any, score: int, **over: Any) -> dict[str, Any]:
    threat = {"stix_id": "intrusion-set--1", "name": "T", "relevant": relevant, "score": score, "reason": "r"}
    if factors is not _ABSENT:
        threat["factors"] = factors
    return {**threat, **over}


def _finalize(threat: dict[str, Any], **kw: Any) -> dict[str, Any]:
    answer = json.loads(cr.correct_relevance_answer(json.dumps({"threats": [threat]}), 50, **kw))
    out: dict[str, Any] = answer["threats"][0]
    return out


def _all_factors(score: int) -> list[dict[str, Any]]:
    return [{"name": name, "score": score, "evidence": "e"} for name in ba.CTEM_RELEVANCE_WEIGHTS]


@_UNREADABLE
def test_a_relevant_threat_not_scored_keeps_its_verdict_and_says_so(factors: Any) -> None:
    out = _finalize(_threat(factors, True, 69))
    assert out["relevant"] is True and out["score"] == 69
    assert out.get("below_bar_settled") is None
    assert out["reason"] == f"r Platform correction: {cr.NOT_SCORED}"
    assert "not scored" in out["reason"] and "score it again" in out["reason"]


@_UNREADABLE
def test_a_not_relevant_threat_not_scored_is_never_settled_and_its_close_is_refused(factors: Any) -> None:
    out = _finalize(_threat(factors, False, 12))
    assert out["relevant"] is False and out["score"] == 12
    assert out["below_bar_settled"] is False
    assert cr.NOT_SCORED in out["reason"]
    scoping = {"verdict": "unproven", "score": 12, "bar": 50, "below_bar_settled": out["below_bar_settled"]}
    assert rules.not_relevant_close_refusal(scoping)


@pytest.mark.parametrize("known_exploited", [False, True])
def test_a_settled_flag_the_analyst_wrote_on_a_threat_not_scored_is_rewritten(known_exploited: bool) -> None:
    """Clean exposure reads settle a scored known-exploited threat, never one that was not scored."""
    over = {"known_exploited": known_exploited, "exposure_confirmed": False, "exposure_reads": _CLEAN_READS}
    out = _finalize(_threat([], False, 0, below_bar_settled=True, **over))
    assert out["below_bar_settled"] is False
    assert "below_bar_settled set to false: a threat that was not scored" in out["reason"]


def test_a_relevant_threat_not_scored_loses_a_settled_flag() -> None:
    out = _finalize(_threat([], True, 69, below_bar_settled=True))
    assert out["relevant"] is True and out["below_bar_settled"] is None
    assert "below_bar_settled cleared: a relevant threat" in out["reason"]


@_UNREADABLE
@pytest.mark.parametrize("claimed", [True, False])
def test_the_exploitation_floor_holds_without_a_score(factors: Any, claimed: bool) -> None:
    over = {"known_exploited": True, "exposure_confirmed": True, "exposure_reads": _CONFIRMED_READS}
    out = _finalize(_threat(factors, claimed, 30, **over))
    assert out["relevant"] is True and out["score"] == 30
    assert out.get("below_bar_settled") is None
    assert out["relevance_override"] == (
        "Relevant by the exploitation floor: known exploited with a confirmed exposure, not scored."
    )
    flipped = "relevant set to true: known exploited with a confirmed exposure, the exploitation floor."
    assert (flipped in out["reason"]) is not claimed
    assert "None" not in out["reason"]


def test_the_checks_that_need_no_score_still_run() -> None:
    over = {"known_exploited": True, "exposure_confirmed": True, "exposure_reads": _CLEAN_READS}
    out = _finalize(_threat([], False, 30, **over), search=True)
    assert out["known_exploited_unconfirmed"] is True and out["exposure_unbacked"] is True
    assert out["relevant"] is False and out["below_bar_settled"] is False
    assert cr.WEB_CHECK_NOT_RUN in out["reason"]
    reads = _finalize(_threat(None, False, 30, known_exploited=True, exposure_reads=_CLEAN_READS), calls=[])
    assert [read["result"] for read in reads["exposure_reads"]] == ["not_run", "not_run"]


def test_an_answer_already_said_not_scored_is_left_as_it_is() -> None:
    once = json.dumps({"threats": [_finalize(_threat([], False, 12))]})
    assert cr.correct_relevance_answer(once, 50) is once


def test_an_entry_that_is_not_a_verdict_is_left_as_written() -> None:
    for entry in ({"name": "x", "relevant": True}, {"name": "x", "score": 40}, {"name": "x", "factors": []}):
        content = json.dumps({"threats": [entry]})
        assert cr.correct_relevance_answer(content, 50) is content


def test_six_factors_at_0_are_a_score_of_0_as_before() -> None:
    out = _finalize(_threat(_all_factors(0), True, 69))
    assert out["score"] == 0 and out["relevant"] is False and out["below_bar_settled"] is True
    assert out["reason"] == "r Platform correction: relevant set to false: score 0 under the bar 50."


def test_a_factor_left_out_still_scores_0() -> None:
    kept = _all_factors(80)[:2]
    expected = cr.weighted_score([*kept, *_all_factors(0)[2:]])
    out = _finalize(_threat(kept, False, 0))
    assert out["score"] == expected and expected
    assert "not scored" not in out["reason"]


def test_the_orchestrator_delegates_again_instead_of_asking_evidence() -> None:
    relevance = _ORCHESTRATOR.split("1. **Relevance.**", 1)[1].split("2. **Review", 1)[0]
    rule = next(s for s in relevance.split(". ") if "the threat was not scored" in s)
    assert "file no evidence request and no close gate" in rule
    assert "delegate to the Threat Relevance Analyst again for that threat alone" in rule
    # Read before the rule that answers `below_bar_settled` false with an evidence request.
    assert relevance.index(rule) < relevance.index("`below_bar_settled` false: record an evidence request")
