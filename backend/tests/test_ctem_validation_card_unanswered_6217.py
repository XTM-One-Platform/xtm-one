"""#6217: the unanswered line closes a full validation card, never leads it.

Lab end-to-end on ca447cc8 (run 15e66043-5d07-4523-9027-47a3bcd724bd): the partial-scenario validation card of #6211
composed to about 760 characters, so the platform's "If nobody answers" line had no room under the cap and the
fallback put it first, pushing the agent's question and why-now to lines 2 and 3. The golden card now runs through
``with_unanswered_line`` as ``create_work_item`` does.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.services.ctem.core import card_leads
from app.services.ctem.decisions import card_quality as quality
from app.services.decision_ask import MAX_CONTEXT_CHARS, normalize_ask
from tests.test_ctem_validation_card_subject_6211 import _QUESTION, _SECOND, _WHY_NOW, _card

_KEY = f"ctem:validation:{uuid.uuid4()}"


def _filed() -> dict[str, Any]:
    out = quality.with_unanswered_line(_KEY, _card())
    stored = normalize_ask(out)
    assert stored is not None
    return stored


def test_the_composed_card_has_no_room_for_the_line_alone() -> None:
    # The case the lab met: the platform line does not fit after the whole composed context.
    context = str(_card()["context"])
    assert len(context) + 1 + len(card_leads.UNANSWERED_LINE) > MAX_CONTEXT_CHARS


def test_the_filed_validation_card_keeps_its_exact_visible_text() -> None:
    # Golden text (release insurance, Sam, 18 Dec 2026), as create_work_item stores it.
    card = _filed()
    assert card["context"] == "\n".join(
        [
            _QUESTION,
            _WHY_NOW,
            "Run results at risk: the security system collector check failed in OpenAEV, so a run's results would "
            "come back unscored until an OpenAEV administrator repairs it.",
            "Results read outside OpenAEV: option B takes its results directly from the EDR, so they do not depend "
            "on this check.",
            "Partial scenario: 3 of 4 techniques are playable; 1 will not be tested: 1 without a payload.",
            card_leads.UNANSWERED_LINE,
        ]
    )
    assert len(card["context"]) <= MAX_CONTEXT_CHARS


def test_the_agent_text_cut_stays_whole_under_full_context() -> None:
    card = _filed()
    assert _SECOND in str(card["context_full"])
    assert str(card["context_full"]).endswith(card_leads.UNANSWERED_LINE)
    assert quality.IF_UNANSWERED not in quality.missing_answers(card)
    # Filed again from the stored card: unchanged.
    assert quality.with_unanswered_line(_KEY, card) == card


def test_a_context_whose_first_sentence_cannot_sit_beside_the_line_still_shows_it() -> None:
    long_sentence = "Server " + "x" * (MAX_CONTEXT_CHARS - 20) + " is exposed."
    ask = {**_card(), "context": long_sentence, "context_full": long_sentence}
    out = quality.with_unanswered_line(_KEY, ask)
    assert card_leads.UNANSWERED_LINE in out["context"] and len(out["context"]) <= MAX_CONTEXT_CHARS
