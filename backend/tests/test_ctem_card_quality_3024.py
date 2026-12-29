"""CTEM decision cards: quality barriers restored and hardened, every option kind allowed (#3024).

``services/ctem/decisions/card_quality.py`` refuses a CTEM gate card a person cannot
understand or that carries useless lines, each refusal naming the field and
the fix. It never refuses an option for what it does (#3015): reject and clean
up, skip the validation, a ticket instead and do not run stay legitimate.
"""

from __future__ import annotations

import uuid

import pytest

from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.decisions import remediation_decision as rd
from app.services.ctem.decisions.card_quality import id_label_problem, refuse_low_quality, wording_advice
from app.services.ctem.validation import gate_options as ctem_gate_options

KEY = f"ctem:validation:{uuid.uuid4()}"

GOOD = {
    "question": "Do we run the validation scenario on the payment servers?",
    "context": "Ransomware group activity matches three techniques the servers are exposed to; the scenario tests them.",
    "options": [
        {"key": "approve", "label": "Run the validation now", "effect": "The scenario runs on the 4 servers today."},
        {
            "key": "do_not_run",
            "label": "Do not run it",
            "effect": "Nothing runs; the case stays open without a measurement.",
        },
        {
            "key": "skip_validation",
            "label": "Skip the validation",
            "effect": "The case moves to remediation without a test of the exposure.",
        },
        {
            "key": "ticket_instead",
            "label": "Open a ticket instead",
            "effect": "The server owners get a ticket to check the exposure by hand.",
        },
        {
            "key": "reject_cleanup",
            "label": "Reject and clean up",
            "effect": "The scenario and its package are deleted; the case closes as not relevant.",
        },
    ],
    "recommendation": "approve",
}


def _with(**changes: object) -> dict:
    return {**GOOD, **changes}


def _option(key: str, **changes: object) -> dict:
    return _with(options=[{**o, **changes} if o["key"] == key else o for o in GOOD["options"]])


def test_every_option_kind_is_accepted_and_the_cleanup_asks_twice() -> None:
    refuse_low_quality(KEY, GOOD)
    out = ctem_gate_options.confirm_cleanups(GOOD)
    confirmed = {o["key"] for o in out["options"] if o.get("confirm") is True}
    assert confirmed >= {"reject_cleanup"}


def test_an_item_that_is_not_a_ctem_gate_is_never_read() -> None:
    refuse_low_quality("dev:other", _option("approve", label="do_not_run"))
    refuse_low_quality(KEY, None)


@pytest.mark.parametrize("label", ["do_not_run", "CVE-2024-3094", "opt_2 cve_1", "ctem:remediation"])
def test_an_option_label_made_of_ids_is_refused_with_its_fix(label: str) -> None:
    with pytest.raises(ValueError, match="an id or a key, not words") as exc:
        refuse_low_quality(KEY, _option("approve", label=label))
    message = str(exc.value)
    assert "plain words" in message and "Every option kind stays allowed" in message


@pytest.mark.parametrize("label", ["Run the validation now", "Upgrade to 2.4.1", "Patch CVE-2024-3094 now"])
def test_a_label_in_words_with_a_reference_passes(label: str) -> None:
    assert id_label_problem(label) == ""


@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("context", "The run set validation_plan on the case."),
        ("context", "Answered by `sync_case` tomorrow."),
    ],
)
def test_an_internal_name_in_the_text_is_refused(field: str, text: str) -> None:
    with pytest.raises(ValueError, match="internal field, tool or key name"):
        refuse_low_quality(KEY, _with(**{field: text}))


def test_an_internal_name_in_an_effect_is_refused() -> None:
    with pytest.raises(ValueError, match=r"options\[approve\]\.effect"):
        refuse_low_quality(KEY, _option("approve", effect="Sets trigger_path and runs the scenario."))


def test_a_package_named_by_the_question_is_the_matter_not_plumbing() -> None:
    refuse_low_quality(
        KEY,
        _with(
            question="Do we upgrade python_dateutil on the build servers?",
            context="python_dateutil 2.8.0 runs on 3 servers; 2.8.2 fixes the flaw.",
        ),
    )


def test_a_missing_effect_is_refused() -> None:
    with pytest.raises(ValueError, match="effect is missing"):
        refuse_low_quality(KEY, _option("ticket_instead", effect=""))


def test_an_effect_that_repeats_its_label_is_refused() -> None:
    with pytest.raises(ValueError, match="repeats its label"):
        refuse_low_quality(KEY, _option("ticket_instead", effect="Open a ticket instead."))


def test_a_duplicate_option_is_refused() -> None:
    twice = {"key": "approve_again", "label": "Run the validation now", "effect": "Something else happens here."}
    with pytest.raises(ValueError, match="same as option approve"):
        refuse_low_quality(KEY, _with(options=[*GOOD["options"], twice]))


def test_a_near_identical_effect_is_refused() -> None:
    near = {"key": "run_today", "label": "Launch the test", "effect": "The scenario runs on the 4 servers today!"}
    with pytest.raises(ValueError, match="same as option approve"):
        refuse_low_quality(KEY, _with(options=[*GOOD["options"], near]))


def test_options_without_a_recommendation_are_refused() -> None:
    with pytest.raises(ValueError, match="recommendation is missing"):
        refuse_low_quality(KEY, _with(recommendation=""))


def test_a_context_repeating_the_question_is_refused() -> None:
    with pytest.raises(ValueError, match="repeats the question"):
        refuse_low_quality(KEY, _with(context="Do we run the validation scenario on the payment servers"))


@pytest.mark.parametrize("text", ["Please note the scenario is long.", "The tool call returned 3 servers."])
def test_filler_and_plumbing_are_refused(text: str) -> None:
    with pytest.raises(ValueError, match="filler or internal plumbing"):
        refuse_low_quality(KEY, _with(context=text))


def test_an_unexplained_acronym_is_a_warning_and_a_spelled_out_one_is_not() -> None:
    ask = _with(context="The BRP owner agreed to the test window because the scenario is ready.")
    refuse_low_quality(KEY, ask)
    (warning,) = wording_advice(KEY, ask)
    assert "BRP" in warning
    spelled = "The business recovery plan (BRP) owner agreed to the test window because the scenario is ready."
    assert wording_advice(KEY, _with(context=spelled)) == []
    assert wording_advice(KEY, _with(context="The CVE is exploited in the wild per CISA KEV; EPSS is 0.94.")) == []


@pytest.mark.parametrize("text", ["See the run for details.", "Full detail in the agent's logs.", "Open the trace."])
def test_a_pointer_to_the_run_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="run, trace or transcript"):
        ctem_gate_order.refuse_run_pointer(KEY, _with(context=text))


def test_a_remediation_option_labelled_with_an_id_is_refused_at_parse() -> None:
    with pytest.raises(rd.DecisionInputError, match="an id or a key, not words"):
        rd.parse_options([{"key": "A", "label": "ticket_instead"}])


def test_an_unsourced_cost_stays_refused() -> None:
    with pytest.raises(rd.DecisionInputError, match="no source"):
        rd.parse_options([{"key": "A", "label": "Upgrade the library", "cost": 1200}])


def test_remediation_options_of_every_kind_parse() -> None:
    options = rd.parse_options(
        [
            {"key": "A", "label": "Upgrade the library on the build servers"},
            {"key": "B", "label": "Open a ticket instead"},
            {"key": "C", "label": "Do not remediate, accept the risk"},
            {"key": "D", "label": "Decommission the host", "irreversible": True},
        ]
    )
    assert [o.key for o in options] == ["A", "B", "C", "D"]
