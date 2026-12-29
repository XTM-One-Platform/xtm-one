"""Remediation decision of a CTEM case (CTEM-17, gate B): decided by policy out of the box, configurable.

``services/ctem/decisions/remediation_decision.py``: the gate's level or pin always
wins; otherwise the approval threshold applies only when the organization set
one; with none, the recommended option is applied by policy. A waiting
decision is an ask of the unified decision system, never a CTEM-only card, and
a user who cannot read OpenCRQ sees no expected-loss figure.
"""

from __future__ import annotations

import pytest

from app.agents.builtin_fleet_docs import CTEM_GATE_KEYS
from app.services.ctem.cases import decision_notes
from app.services.ctem.decisions import remediation_decision as rd

#: Where each figure of the options below was read (#2935): a scenario run and two what-ifs.
SOURCES = {
    "cost": "treatment plan disable HTTP/2",
    "expected_loss_before": "what-if HTTP/2 off",
    "expected_loss_after": "what-if HTTP/2 off",
}

OPTIONS = [
    {
        "key": "A",
        "label": "Turn HTTP/2 off on all controllers",
        "cost": 6000,
        "expected_loss_before": 19_600_000,
        "expected_loss_after": 900_000,
        "time_to_apply": "2 h per cluster",
        "runbook": "disable-http2",
        "preapproved": True,
        "sources": SOURCES,
    },
    {
        "key": "C",
        "label": "Move routes to the new gateway",
        "cost": 120_000,
        "expected_loss_before": 19_600_000,
        "expected_loss_after": 150_000,
        "time_to_apply": "8 weeks",
        "sources": SOURCES,
    },
]


def _parsed() -> list[rd.RemediationOption]:
    return rd.parse_options(OPTIONS)


def test_the_gate_key_is_in_the_ctem_catalog() -> None:
    assert decision_notes.GATE_KEY in CTEM_GATE_KEYS


def test_no_threshold_is_decided_by_policy() -> None:
    decision = rd.decide(_parsed(), "C", gate_waits=False, gate_by="level low", approval_threshold=None)
    assert not decision.waits and decision.chosen == "C"
    assert decision.reason == "decided by policy (level low)"


def test_a_gate_that_waits_always_wins() -> None:
    decision = rd.decide(_parsed(), "A", gate_waits=True, gate_by="pin wait", approval_threshold=None)
    assert decision.waits and decision.chosen == "" and "pin wait" in decision.reason


@pytest.mark.parametrize(
    ("threshold", "waits"),
    [(19_600_001, False), (19_600_000, False), (19_599_999, True)],
)
def test_threshold_at_above_and_below(threshold: float, waits: bool) -> None:
    decision = rd.decide(_parsed(), "C", gate_waits=False, gate_by="level low", approval_threshold=threshold)
    assert decision.waits is waits
    assert decision.chosen == ("" if waits else "C")


def test_a_preapproved_runbook_proceeds_above_the_threshold() -> None:
    decision = rd.decide(_parsed(), "A", gate_waits=False, gate_by="level low", approval_threshold=1000)
    assert not decision.waits and decision.chosen == "A" and "disable-http2" in decision.reason


def test_a_threshold_with_unknown_loss_waits() -> None:
    parsed = rd.parse_options([{"key": "A", "label": "Patch"}])
    decision = rd.decide(parsed, "A", gate_waits=False, gate_by="level low", approval_threshold=10)
    assert decision.waits and "unknown" in decision.reason


def test_a_decider_without_opencrq_read_sees_no_figures() -> None:
    decision = rd.decide(
        _parsed(), "C", gate_waits=False, gate_by="level low", approval_threshold=None, figures_visible=False
    )
    note = rd.outcome_note(decision, _parsed())
    assert "19,600,000" not in note and "cost" not in note and "8 weeks" in note
    ask = rd.decision_ask("Disable HTTP/2", _parsed(), "C", figures=False, reason="the gate waits (pin wait)")
    assert all("expected loss" not in o["effect"] for o in ask["options"])


@pytest.mark.parametrize("threshold", [None, 100.0, 50_000_000.0])
def test_the_case_trail_never_carries_a_figure_even_for_a_decider_with_opencrq_read(threshold: float | None) -> None:
    """Every viewer of the case reads its history, whatever their own OpenCRQ access (review on #1003)."""
    decision = rd.decide(
        _parsed(), "C", gate_waits=False, gate_by="level low", approval_threshold=threshold, figures_visible=True
    )
    note = rd.outcome_note(decision, _parsed())
    for figure in ("19,600,000", "19600000", "120,000", "150,000", "cost", "expected loss 1", "100", "5e+07"):
        assert figure not in decision.case_reason and figure not in note
    assert "8 weeks" in note


def test_the_waiting_ask_is_a_unified_decision_with_figures() -> None:
    ask = rd.decision_ask("Disable HTTP/2", _parsed(), "A", figures=True, reason="the gate waits (pin wait)")
    assert set(ask) >= {"question", "context", "options", "recommendation"}
    assert ask["recommendation"] == "A"
    assert "expected loss 19,600,000 before, 900,000 after" in ask["options"][0]["effect"]


@pytest.mark.parametrize(
    "options",
    [
        [],
        [{"key": "A"}],
        [{"key": "A", "label": "x"}, {"key": "a", "label": "y"}],
        [{"key": "A", "label": "x", "cost": -1, "sources": SOURCES}],
        [{"key": "A", "label": "x", "cost": 1, "sources": "a scenario"}],
    ],
)
def test_bad_options_are_refused(options: list[dict[str, object]]) -> None:
    with pytest.raises(rd.DecisionInputError):
        rd.parse_options(options)


def test_an_unknown_recommendation_is_refused() -> None:
    with pytest.raises(rd.DecisionInputError):
        rd.decide(_parsed(), "Z", gate_waits=False, gate_by="level low", approval_threshold=None)


def test_preapproved_needs_a_runbook() -> None:
    (option,) = rd.parse_options([{"key": "A", "label": "x", "preapproved": True}])
    assert option.preapproved is False


@pytest.mark.parametrize(
    ("option", "reason"),
    [
        ({"key": "A", "label": "Revert to 0a1b2c3d4e5f"}, "hexadecimal id or SHA"),
        ({"key": "A", "label": "Restore control 3f2b8c1e-4d5a-4b6c-9d7e-8f9a0b1c2d3e"}, "UUID"),
        ({"key": "A", "label": "Patch", "time_to_apply": "by 2026-11-28T22:00Z"}, "machine timestamp"),
        (
            {"key": "A", "label": "Patch", "runbook": "rollback-0a1b2c3d4e5f", "preapproved": True},
            "hexadecimal id or SHA",
        ),
    ],
)
def test_an_option_a_person_cannot_read_is_refused_with_its_reason(option: dict[str, object], reason: str) -> None:
    """The card guard's reason reaches the agent before the case lock, on every path (#2899)."""
    with pytest.raises(rd.DecisionInputError, match=reason):
        rd.parse_options([option])


def test_the_same_option_in_plain_words_is_accepted_and_builds_its_card() -> None:
    parsed = rd.parse_options([{"key": "A", "label": "Revert to the last signed release"}])
    ask = rd.decision_ask("Disable HTTP/2", parsed, "A", figures=True, reason="the gate waits (pin wait)")
    assert ask["options"][0]["label"] == "Revert to the last signed release"


def test_a_card_the_guard_refuses_is_a_decision_input_error() -> None:
    """A caller-authored text the card refuses is a refusal with the reason, not a plain ValueError (#2899)."""
    with pytest.raises(rd.DecisionInputError, match="machine timestamp"):
        rd.decision_ask("Chrome", _parsed(), "A", figures=True, reason="the gate waits until 2026-11-28T22:00Z")


@pytest.mark.parametrize(
    ("title", "question"),
    [
        (
            "Weak certificate key on 56ed17b9-def0-4aaf-8645-c77ef02817d3",
            "Which remediation do we apply to the case Weak certificate key?",
        ),
        ("Outdated agent on host 0a1b2c3d4e5f", "Which remediation do we apply to the case Outdated agent on host?"),
        ("3f2b8c1e-4d5a-4b6c-9d7e-8f9a0b1c2d3e", "Which remediation do we apply to this CTEM case?"),
        ("Disable HTTP/2", "Which remediation do we apply to the case Disable HTTP/2?"),
    ],
)
def test_a_case_title_holding_an_id_builds_a_readable_card(title: str, question: str) -> None:
    """The case title is platform-derived: its ids are left out of the question, never a refusal (#4484)."""
    ask = rd.decision_ask(title, _parsed(), "A", figures=True, reason="the gate waits")
    assert ask["question"] == question


def test_a_caller_option_holding_an_id_is_still_refused_on_an_id_bearing_case() -> None:
    """Only the case-derived title is cleaned; the caller's own option text keeps the guard (#4484)."""
    with pytest.raises(rd.DecisionInputError, match="UUID"):
        rd.parse_options([{"key": "A", "label": "Restore control 3f2b8c1e-4d5a-4b6c-9d7e-8f9a0b1c2d3e"}])
