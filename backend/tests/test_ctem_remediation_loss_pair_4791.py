# SPDX-License-Identifier: Apache-2.0

"""An option's expected loss counts only as a before/after pair from one what-if (#4791).

Replay of a decision card that read ``expected loss 317,097 USD before, not priced
after``: the loop passed the expected loss of an unrelated scenario, held as context,
as the option's ``expected_loss_before``. A lone figure is now refused with the pair
rule, an unpriced option reads ``not priced: <reason>`` with no amount, a pair from one
what-if reads as before, and :func:`case_expected_loss` never takes an unpaired figure.
"""

from __future__ import annotations

import pytest

from app.services.ctem.decisions import remediation_decision as rd

_LONE = {
    "key": "accept",
    "label": "Accept TLS 1.2 on the partner endpoint",
    "expected_loss_before": 317_097,
    "sources": {"expected_loss_before": "scenario SaaS outage"},
}


def test_a_lone_expected_loss_before_is_refused_naming_the_pair_rule() -> None:
    with pytest.raises(rd.DecisionInputError) as refused:
        rd.parse_options([_LONE])
    message = str(refused.value)
    assert "option accept gives expected_loss_before without expected_loss_after" in message
    assert "counts only as a pair" in message and "same what-if or treatment plan" in message
    assert "not_priced_reason" in message and "run the what-if for this option" in message


def test_a_lone_expected_loss_after_is_refused_too() -> None:
    option = {"key": "A", "label": "Patch", "expected_loss_after": 10, "sources": {"expected_loss_after": "what-if"}}
    with pytest.raises(rd.DecisionInputError, match="gives expected_loss_after without expected_loss_before"):
        rd.parse_options([option])


def test_a_pair_read_from_two_sources_is_refused() -> None:
    option = {
        **_LONE,
        "expected_loss_after": 1_000,
        "sources": {"expected_loss_before": "scenario SaaS outage", "expected_loss_after": "what-if TLS 1.3"},
    }
    with pytest.raises(rd.DecisionInputError, match="from two sources"):
        rd.parse_options([option])


def test_an_option_with_no_figures_reads_not_priced_with_its_reason_and_no_amount() -> None:
    (parsed,) = rd.parse_options(
        [{"key": "accept", "label": "Accept TLS 1.2", "not_priced_reason": "no what-if for this option"}]
    )
    effect = rd.option_effect(parsed, figures=True, currency="USD")
    assert effect == "not priced: no what-if for this option"
    assert not any(ch.isdigit() for ch in effect)


@pytest.mark.parametrize(
    "sources",
    [
        {"expected_loss": "what-if TLS 1.3 enforced"},
        {"expected_loss_before": "what-if TLS 1.3 enforced", "expected_loss_after": "what-if TLS 1.3 enforced"},
    ],
    ids=["one-pair-source", "same-source-each"],
)
def test_a_pair_from_one_what_if_reads_before_and_after(sources: dict[str, str]) -> None:
    (parsed,) = rd.parse_options(
        [
            {
                "key": "enforce",
                "label": "Enforce TLS 1.3",
                "expected_loss_before": 317_097,
                "expected_loss_after": 12_000,
                "sources": sources,
            }
        ]
    )
    assert parsed.loss_paired and parsed.priced
    effect = rd.option_effect(parsed, figures=True, currency="USD")
    assert "expected loss 317,097 USD before, 12,000 USD after" in effect


def test_case_expected_loss_ignores_unpaired_figures() -> None:
    paired = rd.RemediationOption(key="A", label="Patch", expected_loss_before=500, expected_loss_after=50)
    lone = rd.RemediationOption(key="B", label="Accept", expected_loss_before=317_097)
    assert rd.case_expected_loss([paired, lone]) == 500
    assert rd.case_expected_loss([lone]) is None
    assert not lone.priced and lone.loss_paired is False


def test_an_unpaired_figure_never_decides_the_threshold() -> None:
    lone = rd.RemediationOption(key="B", label="Accept", expected_loss_before=1)
    decision = rd.decide([lone], "B", gate_waits=False, gate_by="level low", approval_threshold=1_000)
    assert decision.waits and "unknown" in decision.reason
