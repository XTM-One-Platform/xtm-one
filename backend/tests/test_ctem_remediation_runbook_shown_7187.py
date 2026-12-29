# SPDX-License-Identifier: Apache-2.0

"""The remediation card and the case note always show an option's runbook (#7187).

A runbook that is not pre-approved says how the fix is done and by whom: the
person reads it before deciding. Only ``preapproved`` skips the wait.
"""

from __future__ import annotations

import pytest

from app.services.builtin_tools.ctem_cases import build_ctem_case_tools
from app.services.ctem.decisions import remediation_decision as rd
from app.services.decision_ask import CUT_MARK, MAX_EFFECT_CHARS

RUNBOOK = "Mobilize: ticket to the operators, re-read after"
CLEAN: dict[str, object] = {
    "key": "clean",
    "label": "Clean up the duplicate device record",
    "runbook": RUNBOOK,
    "time_to_apply": "Under 1 hour",
    "residual_risk": "The device stays covered",
    "not_priced_reason": "no figure read",
}
KEEP: dict[str, object] = {"key": "keep", "label": "Keep the record", "not_priced_reason": "no figure read"}


def _card_and_note(option: dict[str, object]) -> tuple[str, str]:
    """The effect of *option* on the waiting card, and the outcome note of the case."""
    options = rd.parse_options([option, KEEP])
    ask = rd.decision_ask("Duplicate record", options, "clean", figures=True, reason="the gate waits (pin wait)")
    decision = rd.decide(options, "clean", gate_waits=True, gate_by="pin wait", approval_threshold=None)
    return ask["options"][0]["effect"], rd.outcome_note(decision, options)


def test_a_runbook_not_preapproved_is_on_the_card_and_in_the_note() -> None:
    effect, note = _card_and_note(CLEAN)
    assert effect == (
        "residual risk: The device stays covered; time to apply Under 1 hour; not priced: no figure read; "
        f"how: {RUNBOOK}"
    )
    assert f"how: {RUNBOOK}" in note
    assert "pre-approved" not in effect and "pre-approved" not in note


def test_a_preapproved_runbook_keeps_its_wording_once() -> None:
    for text in _card_and_note({**CLEAN, "preapproved": True}):
        assert text.count(f"pre-approved runbook {RUNBOOK}") == 1
        assert text.count(RUNBOOK) == 1 and "how:" not in text


def test_an_option_without_a_runbook_reads_as_before() -> None:
    effect, note = _card_and_note({k: v for k, v in CLEAN.items() if k != "runbook"})
    assert effect == "residual risk: The device stays covered; time to apply Under 1 hour; not priced: no figure read"
    assert "how:" not in note and "runbook" not in note


@pytest.mark.parametrize(("preapproved", "waits"), [(False, True), (True, False)])
def test_only_a_preapproved_runbook_skips_the_threshold_wait(preapproved: bool, waits: bool) -> None:
    options = rd.parse_options([{**CLEAN, "preapproved": preapproved}, KEEP])
    decision = rd.decide(options, "clean", gate_waits=False, gate_by="level low", approval_threshold=10)
    assert decision.waits is waits


def test_a_runbook_that_overflows_the_line_is_refused_and_never_cut() -> None:
    option: dict[str, object] = {
        "key": "clean",
        "label": "Clean up",
        "residual_risk": "r" * rd.TEXT_LIMITS["residual_risk"],
        "not_priced_reason": "n" * rd.TEXT_LIMITS["not_priced_reason"],
    }
    rd.parse_options([option])
    option["runbook"] = "b" * rd.TEXT_LIMITS["runbook"]
    with pytest.raises(rd.DecisionInputError, match="option clean effect is") as refused:
        rd.parse_options([option])
    assert str(MAX_EFFECT_CHARS) in str(refused.value) and "runbook" in str(refused.value)
    # The longest runbook that fits is shown whole.
    while True:
        try:
            (parsed,) = rd.parse_options([option])
            break
        except rd.DecisionInputError:
            option["runbook"] = str(option["runbook"])[:-1]
    effect = rd.option_effect(parsed, figures=True, currency="EUR")
    assert effect.endswith(f"how: {option['runbook']}") and CUT_MARK not in effect


def test_the_tool_schema_says_the_runbook_is_on_the_card() -> None:
    definitions, _executor = build_ctem_case_tools(user_id="u", agent_id="a")
    (tool,) = [d for d in definitions if d.name == "decide_ctem_case_remediation"]
    runbook = tool.input_schema["properties"]["options"]["items"]["properties"]["runbook"]
    assert "on the card" in runbook["description"] and runbook["maxLength"] == rd.TEXT_LIMITS["runbook"]
