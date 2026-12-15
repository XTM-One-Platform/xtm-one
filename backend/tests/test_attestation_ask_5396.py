"""An attestation ask carries no recommendation (#5396).

The owner-notice card of a CTEM mobilization ("Did you send the drafted
notice?", options "Sent" / "Not sent") asks the person for a fact the agent
does not know. The needs_human guard required ``ask.recommendation`` on every
ask, so the card was refused (the notice lost its follow-up) or filed with
"Sent" recommended (a one-click false attestation).

* ``ask.kind: "attestation"`` (or every option ``needs_text``, a reading) is
  accepted without a recommendation by :func:`person_ask_missing` and
  :func:`ask_is_complete`; a recommendation written on it is refused.
* Every other needs_human ask is still refused naming ``ask.recommendation``.
* No card marks an option recommended on an attestation; a CTEM gate's
  quality check accepts it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from app.services.ctem_card_quality import refuse_low_quality
from app.services.decision_ask import (ATTESTATION_RECOMMENDATION_MESSAGE,
                                       is_attestation, normalize_ask,
                                       person_ask_missing,
                                       refuse_incomplete_person_ask)
from app.services.work_item_blocked_refs import (
    ASK_REQUIRED_MESSAGE, ask_is_complete, refuse_needs_human_without_ask)

_ATTESTATION: dict[str, Any] = {
    "kind": "attestation",
    "question": "Did you send the drafted notice to the owners of the two servers?",
    "context": "The mobilization was approved. The notice was drafted for you to send.\nRecipients: the server owners.",
    "options": [
        {"key": "sent", "label": "Sent", "effect": "The owners were told; the loop waits on the ticket."},
        {
            "key": "not_sent",
            "label": "Not sent",
            "effect": "Nobody was told yet; the drafted notice stays open for you.",
        },
    ],
}


def _stored(raw: dict[str, Any]) -> dict[str, Any]:
    ask = normalize_ask(raw)
    assert ask is not None
    return ask


def test_an_attestation_is_stored_with_its_kind_and_no_recommendation() -> None:
    ask = _stored(_ATTESTATION)
    assert ask["kind"] == "attestation"
    assert "recommendation" not in ask
    assert is_attestation(ask)


def test_the_guard_accepts_an_attestation_without_recommendation() -> None:
    ask = _stored(_ATTESTATION)
    assert person_ask_missing(ask) == []
    assert ask_is_complete(ask) is True
    refuse_incomplete_person_ask(ask)
    refuse_needs_human_without_ask(True, ask)


def test_a_recommendation_on_an_attestation_is_refused() -> None:
    with pytest.raises(ValueError) as caught:
        normalize_ask({**_ATTESTATION, "recommendation": "sent"})
    assert str(caught.value) == ATTESTATION_RECOMMENDATION_MESSAGE


def test_an_unknown_kind_is_refused_and_decision_is_the_default() -> None:
    with pytest.raises(ValueError, match=r"ask\.kind"):
        normalize_ask({**_ATTESTATION, "kind": "survey"})
    ask = _stored({**_ATTESTATION, "kind": "decision", "recommendation": "not_sent"})
    assert "kind" not in ask and not is_attestation(ask)


def test_a_decision_without_recommendation_is_still_refused() -> None:
    plain = _stored({k: v for k, v in _ATTESTATION.items() if k != "kind"})
    assert "ask.recommendation" in person_ask_missing(plain)
    assert ask_is_complete(plain) is False
    with pytest.raises(ValueError) as caught:
        refuse_needs_human_without_ask(True, plain)
    assert str(caught.value).startswith(ASK_REQUIRED_MESSAGE)
    assert "attestation" in ASK_REQUIRED_MESSAGE


def test_a_reading_whose_every_option_needs_text_is_an_attestation() -> None:
    reading = _stored(
        {
            "question": "Which sensor version runs on the server?",
            "context": "The vendor fixed the flaw in version 7.12.",
            "options": [
                {"key": "read", "label": "I read the version", "needs_text": True},
                {"key": "other", "label": "Another reading", "needs_text": True},
            ],
        }
    )
    assert is_attestation(reading)
    assert person_ask_missing(reading) == []
    # One option without needs_text: a decision, its recommendation still required.
    mixed = {**reading, "options": [reading["options"][0], {"key": "unreachable", "label": "Unreachable"}]}
    assert not is_attestation(mixed)
    assert "ask.recommendation" in person_ask_missing(mixed)


def test_the_ctem_card_quality_check_accepts_an_attestation() -> None:
    ask = _stored(_ATTESTATION)
    refuse_low_quality("ctem:f1:owner-notice:case-1", ask)
    refuse_low_quality("ctem:f1:case-mobilize:case-1", ask)
    plain = {k: v for k, v in ask.items() if k != "kind"}
    with pytest.raises(ValueError, match="recommendation"):
        refuse_low_quality("ctem:f1:case-mobilize:case-1", plain)


def test_no_teams_card_marks_an_option_recommended_on_an_attestation() -> None:
    from app.services.decision_cards import _answer_actions, _ask_body

    ask = _stored(_ATTESTATION)
    view: Any = SimpleNamespace(decision=SimpleNamespace(kind="work_item", public_id="work_item:x", id="x"))
    body, _actions = _answer_actions(view, ask, "en")
    choices = next(part for part in body if part.get("type") == "Input.ChoiceSet")
    assert [c["title"] for c in choices["choices"]] == ["Sent", "Not sent"]
    assert "value" not in choices
    rendered = repr(_ask_body(ask, "work_item", "en", show_effects=True))
    assert "ecommended" not in rendered
