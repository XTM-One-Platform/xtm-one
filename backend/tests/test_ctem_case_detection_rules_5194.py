# SPDX-License-Identifier: Apache-2.0

"""The detection rules a case lists for its readers, opened as artifacts on the case page (#5194)."""

from __future__ import annotations

from app.services import ctem_cases_view as view_of


def _gap(key: str, **fields: object) -> dict[str, object]:
    return {"key": key, "root_cause": "no_rule", "proposed_at": "2026-12-12T10:00:00+00:00", "answer": None, **fields}


def test_only_gaps_with_a_drafted_rule_are_listed_named_by_technique_and_language() -> None:
    rules = view_of.detection_rules_of(
        [
            _gap(
                "h1:T1059.001:no_rule", technique="T1059.001 PowerShell", rule_draft="title: x", rule_language="Sigma"
            ),
            _gap("h1:T1003:no_rule", technique="T1003", rule_draft=None),
            _gap("h2:T1003:no_rule", technique="t1003", rule_draft="rule r {}", rule_language="yara"),
            _gap("h3:lateral:no_rule", technique="lateral movement", rule_draft="q", rule_language="kusto"),
        ]
    )
    assert [r["filename"] for r in rules] == ["T1059.001.sigma", "T1003.yar", "lateral-movement.kql"]
    assert rules[0]["language"] == "sigma" and rules[0]["text"] == "title: x" and rules[0]["outcome"] is None


def test_names_stay_unique_and_an_unknown_language_is_text() -> None:
    rules = view_of.detection_rules_of(
        [
            _gap("h1:T1003:no_rule", technique="T1003", rule_draft="a", rule_language="spl"),
            _gap("h2:T1003:no_rule", technique="T1003", rule_draft="b", rule_language="spl"),
            _gap("h3::no_rule", technique=None, rule_draft="c", rule_language="custom"),
        ]
    )
    assert [r["filename"] for r in rules] == ["T1003.spl", "T1003-2.spl", "rule.txt"]


def test_the_answer_outcome_is_carried() -> None:
    rules = view_of.detection_rules_of(
        [_gap("h1:T1003:no_rule", technique="T1003", rule_draft="a", rule_language="eql", answer={"outcome": "done"})]
    )
    assert rules[0]["outcome"] == "done" and rules[0]["filename"] == "T1003.eql"
