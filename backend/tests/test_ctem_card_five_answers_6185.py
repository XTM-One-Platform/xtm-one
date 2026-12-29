"""#6185 fix 5: the five visible answers of a CTEM gate card.

Fix 5: the visible card says what this is about, why now, what exactly fails and who fixes it, what each
option does, and what happens if nobody answers. A missing effect is a refusal; the other answers the agent
owes are a write warning (#6474); what happens without an answer is written by the platform.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services.ctem.decisions import card_quality as quality
from app.services.ctem.decisions.card_quality import (
    ABOUT,
    IF_UNANSWERED,
    UNANSWERED_LINE,
    WHO_FIXES,
    WHY_NOW,
    missing_answers,
    refuse_low_quality,
    with_unanswered_line,
    wording_advice,
)
from app.services.decision_ask import MAX_CONTEXT_CHARS

KEY = f"ctem:validation:{uuid.uuid4()}"

ASK: dict[str, Any] = {
    "question": "Do we run the validation scenario on the payment servers?",
    "context": "Ransomware group activity matches three techniques the payment servers are exposed to.",
    "options": [
        {"key": "approve", "label": "Run the validation now", "effect": "The scenario runs on the 4 servers today."},
        {"key": "do_not_run", "label": "Do not run it", "effect": "Nothing runs; the case stays open."},
    ],
    "recommendation": "approve",
}


def _with(**fields: object) -> dict[str, Any]:
    return {**ASK, **fields}


def test_a_complete_card_misses_only_the_unanswered_line_the_platform_writes() -> None:
    assert missing_answers(ASK) == [IF_UNANSWERED]
    refuse_low_quality(KEY, ASK)
    out = with_unanswered_line(KEY, ASK)
    assert isinstance(out, dict) and out["context"].endswith(UNANSWERED_LINE)
    assert missing_answers(out) == []
    # Written once: a card filed again from the stored one keeps one line.
    assert with_unanswered_line(KEY, out) == out


def test_a_card_that_already_says_it_is_left_as_written() -> None:
    said = _with(context=f"{ASK['context']} Without an answer the case stays open and nothing runs.")
    assert with_unanswered_line(KEY, said) == said


def test_the_unanswered_line_is_never_written_off_a_gate_or_on_an_attestation() -> None:
    assert with_unanswered_line("dev:other", ASK) == ASK
    attestation = {
        "kind": "attestation",
        "question": "Which sensor version runs on the server?",
        "context": "The vendor fixed the flaw in version 7.12.",
        "options": [{"key": "read", "label": "I read the version", "needs_text": True}],
    }
    assert with_unanswered_line(KEY, attestation) == attestation


def test_a_full_context_keeps_the_agent_text_whole_and_the_line_visible() -> None:
    long = " ".join(f"Server {n} was found exposed on its management address." for n in range(20))
    out = with_unanswered_line(KEY, _with(context=long))
    assert isinstance(out, dict)
    assert len(out["context"]) <= MAX_CONTEXT_CHARS and UNANSWERED_LINE in out["context"]
    assert long in out["context_full"]


def test_a_lost_subject_or_no_reason_for_now_is_a_warning_and_the_card_passes() -> None:
    pronoun = _with(context="It reaches the payment servers since the update of 12 December.")
    refuse_low_quality(KEY, pronoun)
    assert wording_advice(KEY, pronoun) == [f"The visible card may not say {ABOUT}."]
    ask = _with(
        question="Which option for the payment servers scenario?", context="The payment servers and the scenario."
    )
    refuse_low_quality(KEY, ask)
    assert wording_advice(KEY, ask) == [f"The visible card may not say {WHY_NOW}."]
    assert wording_advice("dev:other", ask) == []


@pytest.mark.parametrize(("field", "empty"), [("question", ""), ("context", " "), ("options", [])])
def test_an_empty_card_part_stays_refused(field: str, empty: object) -> None:
    with pytest.raises(ValueError, match="is empty"):
        refuse_low_quality(KEY, _with(**{field: empty}))


@pytest.mark.parametrize(
    "context",
    [
        "The 3 payment servers and the scenario.",
        "4 hosts based in the payment zone need a scenario.",
        "The embed speed of the payment servers.",
    ],
)
def test_a_count_or_an_ed_word_is_no_reason_for_now(context: str) -> None:
    # Review of #6203: "3 payment servers" read as a date and "need" / "based" as a past-tense change.
    assert WHY_NOW in missing_answers(_with(question="Which option for the payment servers scenario?", context=context))


@pytest.mark.parametrize(
    "context",
    [
        "The payment servers are exposed since 12 March.",
        "The payment servers were flagged by the scan of 3 Dec.",
        "The payment servers scan of 2026-12-18 raised the scenario.",
    ],
)
def test_a_date_or_a_change_verb_is_a_reason_for_now(context: str) -> None:
    assert WHY_NOW not in missing_answers(
        _with(question="Which option for the payment servers scenario?", context=context)
    )


def test_a_failure_with_nobody_to_repair_it_is_a_warning() -> None:
    ask = _with(context=f"{ASK['context']} The detection collector is offline.")
    refuse_low_quality(KEY, ask)
    assert wording_advice(KEY, ask) == [f"The visible card may not say {WHO_FIXES}."]
    owned = _with(
        context=f"{ASK['context']} The detection collector is offline; the OpenAEV administrator restarts it."
    )
    assert wording_advice(KEY, owned) == []


def test_the_five_answers_are_named_in_order() -> None:
    assert quality.FIVE_ANSWERS[0] == ABOUT and quality.FIVE_ANSWERS[-1] == IF_UNANSWERED
