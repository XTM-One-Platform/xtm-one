# SPDX-License-Identifier: Apache-2.0

"""A remediation option's cost and expected loss name their source, else they are refused (#2935).

Replay of the case shape seen on a CTEM instance: the expected loss before is read
from risk quantification scenario runs, the cost and the expected loss after are
supplied with no source. The call is refused with a readable reason pointing to
``not_priced_reason`` before any gate or threshold is read, so no gate passes, no
case moves and no ticket follows. A figure left out reads "not priced" on the card,
per field, and the approval threshold only ever reads sourced figures. Since #4791 an
expected loss counts only as a before/after pair, so the accepted variants carry a pair or no loss.
"""

from __future__ import annotations

import pytest

from app.services.ctem.decisions import remediation_decision as rd

_REPLAY = {
    "key": "connect_scanner",
    "label": "Connect a vulnerability scanner",
    "cost": 1600,
    "expected_loss_before": 1702,
    "expected_loss_after": 1500,
    "sources": {"expected_loss_before": "scenario runs ransomware and data theft"},
}


def test_the_replayed_case_is_refused_with_a_reason_pointing_to_not_priced_reason() -> None:
    with pytest.raises(rd.DecisionInputError) as refused:
        rd.parse_options([_REPLAY])
    message = str(refused.value)
    assert "option connect_scanner gives cost, expected_loss_after with no source" in message
    assert "not_priced_reason" in message and "sources.cost" in message


@pytest.mark.parametrize("figure", rd.FIGURES)
def test_each_figure_without_a_source_is_refused(figure: str) -> None:
    with pytest.raises(rd.DecisionInputError, match=f"gives {figure} with no source"):
        rd.parse_options([{"key": "A", "label": "Patch", figure: 10, "sources": {"other": "x"}}])


@pytest.mark.parametrize("source", ["", "   ", None])
def test_a_blank_source_is_no_source(source: str | None) -> None:
    with pytest.raises(rd.DecisionInputError, match="with no source"):
        rd.parse_options([{"key": "A", "label": "Patch", "cost": 10, "sources": {"cost": source}}])


def test_a_source_over_its_room_is_refused() -> None:
    with pytest.raises(rd.DecisionInputError, match=r"sources\.cost is 201 characters"):
        rd.parse_options([{"key": "A", "label": "Patch", "cost": 10, "sources": {"cost": "s" * 201}}])


def test_the_same_option_with_the_unsourced_figures_left_out_is_accepted_and_reads_not_priced() -> None:
    option = {k: v for k, v in _REPLAY.items() if k not in ("cost", "expected_loss_before", "expected_loss_after")}
    option["sources"] = {}
    option["not_priced_reason"] = "no what-if or treatment plan for this option"
    (parsed,) = rd.parse_options([option])
    assert parsed.cost is None and parsed.expected_loss_after is None and parsed.expected_loss_before is None
    effect = rd.option_effect(parsed, figures=True, currency="EUR")
    assert effect == "not priced: no what-if or treatment plan for this option"
    assert "unknown" not in effect


def test_the_threshold_rule_reads_sourced_figures_only() -> None:
    """An unsourced figure never reaches ``decide``: under a threshold the sourced loss pair decides."""
    option = {k: v for k, v in _REPLAY.items() if k != "cost"}
    option["sources"] = {"expected_loss": "what-if scanner connected"}
    parsed = rd.parse_options([option])
    within = rd.decide(parsed, "connect_scanner", gate_waits=False, gate_by="level low", approval_threshold=2000)
    assert not within.waits and "1702" in within.reason
    above = rd.decide(parsed, "connect_scanner", gate_waits=False, gate_by="level low", approval_threshold=1000)
    assert above.waits


def test_a_fully_sourced_option_prints_every_figure() -> None:
    sources = {name: "what-if scanner connected" for name in rd.FIGURES}
    (parsed,) = rd.parse_options([{**_REPLAY, "sources": sources}])
    effect = rd.option_effect(parsed, figures=True)
    assert effect.startswith("cost 1,600; expected loss 1,702 before, 1,500 after")
    assert "not priced" not in effect
