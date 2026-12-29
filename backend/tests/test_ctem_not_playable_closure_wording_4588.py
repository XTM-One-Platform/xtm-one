# SPDX-License-Identifier: Apache-2.0

"""#4588: on the not-playable card of a patch case, every option says once and consistently whether its pass
closes the case: a closure claim in the agent's own words never survives next to the opposite platform
sentence, and a claim alone never makes a validation option close a patch case."""

from __future__ import annotations

from typing import Any

from app.services.ctem.validation import control_measurement as measurement
from app.services.ctem.validation import validation_scenario as scenario_mod

_ASK: dict[str, Any] = {
    "question": "How should the fix be validated?",
    "context": "The inventory shows 9 endpoints below the fixed build.",
    "options": [
        {
            "key": "A",
            "label": "Validate on the reduced scenario",
            "effect": "Run the reduced scenario on the endpoints; the case closes only on its pass.",
        },
        {"key": "B", "label": "Validate manually", "effect": "An analyst replays the attack on one endpoint."},
        {"key": "D", "label": "Sample validation", "effect": "Runs on 3 endpoints. Its pass closes the case."},
        {
            "key": "E",
            "label": "Read the installed version",
            "effect": "Read the installed version on every in-scope endpoint.",
        },
    ],
    "recommendation": "A",
}

_NOT_CLOSING_TAIL = "does not close the case"


def _options(ask: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    return scenario_mod._patch_options(ask)


def _claims(effect: str) -> list[str | None]:
    return [measurement.clause_outcome(c) for c in measurement.clauses(effect)]


def test_option_outcome_reads_a_closure_claim_in_any_wording() -> None:
    def outcome(effect: str) -> str | None:
        return measurement.option_outcome({"label": "x", "effect": effect})

    assert outcome("Run it; the case closes only on its pass.") == "closes"
    assert outcome("Its pass closes this case.") == "closes"
    assert outcome("The case is closed once it passes.") == "closes"
    assert outcome("Its pass closes the case.") == "closes"
    assert outcome("Its pass does not close the case.") == "not_closing"
    assert outcome("This never closes the case.") == "not_closing"
    assert outcome("The case is not closed by it.") == "not_closing"
    assert outcome("Reads the installed build on every endpoint.") is None
    # The patch rule the platform prints is a rule, not a claim of the option.
    assert outcome("A patch case closes on remediation evidence only.") is None


def test_validation_options_end_with_one_not_closing_sentence_and_no_contrary_claim() -> None:
    options, _ = _options(_ASK)
    by_label = {o["label"]: o for o in options}
    for label in ("Validate on the reduced scenario", "Validate manually", "Sample validation"):
        effect = by_label[label]["effect"]
        assert effect.count(_NOT_CLOSING_TAIL) == 1, effect
        assert "closes" not in _claims(effect), effect
        assert measurement.option_outcome(by_label[label]) == "not_closing"
    assert by_label["Validate on the reduced scenario"]["effect"].startswith(
        "Run the reduced scenario on the endpoints."
    )
    assert by_label["Sample validation"]["effect"].startswith("Runs on 3 endpoints.")


def test_the_version_read_closes_and_is_recommended_without_an_agent_pick() -> None:
    options, recommendation = _options({**_ASK, "recommendation": ""})
    version = next(o for o in options if o["label"] == "Read the installed version")
    assert version["effect"].endswith("Its pass closes the case.")
    assert version["effect"].count("closes the case") == 1
    assert recommendation == version["key"]
    # #6474: the agent's own pick is never moved.
    options, recommendation = _options(_ASK)
    assert next(o for o in options if o["key"] == recommendation)["label"] == "Validate on the reduced scenario"


def test_a_claim_alone_never_makes_a_validation_option_close_a_patch_case() -> None:
    ask = {**_ASK, "options": [_ASK["options"][2]], "recommendation": "D"}
    options, recommendation = _options(ask)
    assert measurement.option_outcome(options[0]) == "not_closing"
    # No agent option closes the case: the read-only version check is offered (#2970), and the agent's own
    # pick stays the recommendation (#4590), its wording saying once that its pass does not close the case.
    by_key = {o["key"]: o for o in options}
    labels = [o["label"] for o in options]
    assert scenario_mod.VERSION_CHECK_OPTION["label"] in labels
    assert by_key[recommendation]["label"] == "Sample validation"
    assert by_key[recommendation]["effect"].count(_NOT_CLOSING_TAIL) == 1
    assert "closes" not in _claims(by_key[recommendation]["effect"])


def test_without_an_agent_pick_the_version_check_is_recommended() -> None:
    ask = {**_ASK, "options": [_ASK["options"][2]], "recommendation": ""}
    options, recommendation = _options(ask)
    by_key = {o["key"]: o for o in options}
    assert by_key[recommendation]["label"] == scenario_mod.VERSION_CHECK_OPTION["label"]


def test_every_agent_option_of_the_card_states_its_outcome_once() -> None:
    options, _ = _options(_ASK)
    for option in options[: len(_ASK["options"])]:
        claims = [c for c in _claims(option["effect"]) if c is not None]
        assert len(set(claims)) == 1, option["effect"]


def test_the_normalisation_is_idempotent() -> None:
    options, recommendation = _options(_ASK)
    again, again_recommendation = _options({**_ASK, "options": options, "recommendation": recommendation})
    assert [o["effect"] for o in again] == [o["effect"] for o in options]
    assert again_recommendation == recommendation


def test_a_one_sentence_effect_keeps_its_action_when_its_claim_is_dropped() -> None:
    """Review of #4599: a claim joined to the action by "and" drops the claim only, never the action."""
    option = {
        "key": "A",
        "label": "Validate on the reduced scenario",
        "effect": "Run the reduced scenario on the endpoints and close the case on its pass.",
    }
    options, _ = _options({**_ASK, "options": [option, _ASK["options"][3]], "recommendation": "A"})
    effect = options[0]["effect"]
    assert effect.startswith("Run the reduced scenario on the endpoints."), effect
    assert effect.count(_NOT_CLOSING_TAIL) == 1, effect
    assert "closes" not in _claims(effect), effect
    again, _ = _options({**_ASK, "options": options, "recommendation": "A"})
    assert again[0]["effect"] == effect


def test_without_claim_keeps_the_action_part_only() -> None:
    assert measurement.without_claim("Run it and close the case on its pass.") == "Run it."
    assert measurement.without_claim("Run it, then the case closes.") == "Run it."
    assert measurement.without_claim("The case closes only on its pass.") == ""
    assert measurement.without_claim("Reads the build.") == "Reads the build."
