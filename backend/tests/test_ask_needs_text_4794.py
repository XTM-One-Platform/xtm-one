"""An ask option can require the typed value (#4794).

* ``needs_text`` is stored by :func:`normalize_ask` (a boolean only), with the
  ask's optional ``text_label``.
* A run's answer with that option and no text is refused (400); with text the
  run reads ``<key>: <text>``.
* Every card words its text field from the option and refuses the option
  without text; WhatsApp, whose reply buttons carry no text, sends the link.
* :func:`cut_warnings` warns when the ask asks to paste or type a value and no
  option sets ``needs_text``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from app.services.decision_ask import (NEEDS_TEXT_MESSAGE, cut_warnings,
                                       needs_text, normalize_ask,
                                       typed_value_warning)
from app.services.decision_cards import (missing_typed_value, text_field_hint,
                                         typed_option)
from app.services.decision_router import run_response
from fastapi import HTTPException


def _ask(raw: dict[str, Any]) -> dict[str, Any]:
    ask = normalize_ask(raw)
    assert ask is not None
    return ask


_ASK: dict[str, Any] = {
    "question": "Which sensor version runs on the server?",
    "context": "The vendor fixed the flaw in version 7.12.",
    "options": [
        {"key": "read", "label": "I read the version", "needs_text": True},
        {"key": "unreachable", "label": "The server is unreachable"},
    ],
}


def test_needs_text_is_stored_and_text_label_kept() -> None:
    ask = normalize_ask({**_ASK, "text_label": "Type the version you read"})
    assert ask is not None
    assert ask["options"][0]["needs_text"] is True
    assert "needs_text" not in ask["options"][1]
    assert ask["text_label"] == "Type the version you read"
    assert needs_text(ask["options"][0]) and not needs_text(ask["options"][1])


def test_needs_text_is_a_boolean() -> None:
    with pytest.raises(ValueError, match="needs_text is true or false"):
        normalize_ask({**_ASK, "options": [{"key": "read", "label": "Read", "needs_text": "yes"}]})


def test_a_run_answer_with_the_option_and_no_text_is_refused() -> None:
    ask = normalize_ask(_ASK)
    with pytest.raises(HTTPException) as caught:
        run_response(ask, "read", "  ")
    assert caught.value.status_code == 400
    assert caught.value.detail == NEEDS_TEXT_MESSAGE


def test_a_run_answer_with_the_option_and_its_text_reads_key_and_text() -> None:
    ask = normalize_ask(_ASK)
    assert run_response(ask, "READ", "7.12.4") == "read: 7.12.4"
    # Any other option still answers without text.
    assert run_response(ask, "unreachable", None) == "unreachable"


def test_cards_word_the_field_from_the_option_and_refuse_it_without_text() -> None:
    ask = _ask(_ASK)
    typed = typed_option(ask)
    assert typed is not None and typed["key"] == "read"
    assert typed_option(ask, "unreachable") is None
    hint = text_field_hint(ask, "work_item", "en", "card_answer_text")
    assert "I read the version" in hint and "Required" in hint
    labelled = _ask({**_ASK, "text_label": "Type the version you read"})
    assert text_field_hint(labelled, "work_item", "en", "card_answer_text") == "Type the version you read"
    assert missing_typed_value(ask, "read", None) is True
    assert missing_typed_value(ask, "read", "7.12.4") is False
    assert missing_typed_value(ask, "unreachable", None) is False
    # An ask without such an option keeps the optional wording.
    plain = _ask({**_ASK, "options": [{"key": "a", "label": "Yes"}, {"key": "b", "label": "No"}]})
    assert text_field_hint(plain, "work_item", "en", "card_answer_text").endswith("(optional)")


def test_teams_card_labels_the_text_field_required_for_the_option() -> None:
    from app.services.decision_cards import _answer_actions

    ask = _ask(_ASK)
    view: Any = SimpleNamespace(decision=SimpleNamespace(kind="work_item", public_id="work_item:x", id="x"))
    body, _actions = _answer_actions(view, ask, "en")
    field = next(part for part in body if part.get("type") == "Input.Text")
    assert "I read the version" in field["placeholder"]
    assert "I read the version" in field["label"]
    # Another option answers without text: Teams cannot require the field for one choice only.
    assert "isRequired" not in field


def test_whatsapp_sends_the_link_for_an_option_that_needs_text() -> None:
    from app.services.decision_whatsapp import render_whatsapp_decision

    ask = normalize_ask(_ASK)
    row = SimpleNamespace(status="open", ask=ask, kind="work_item", id="x")
    view = SimpleNamespace(decision=row, proposals=(), page_path=None, may_answer=True)
    assert render_whatsapp_decision(view, "en") is None


@pytest.mark.parametrize(
    "question,label",
    [
        ("Which version runs there? I will paste it", "I read the version"),
        ("Which version runs there?", "Type the version"),
        ("Quelle version tourne ?", "Saisir la version lue"),
    ],
)
def test_an_ask_that_asks_for_a_typed_value_without_needs_text_warns(question: str, label: str) -> None:
    options: list[dict[str, Any]] = [{"key": "a", "label": label}, {"key": "b", "label": "Unreachable"}]
    raw = {"question": question, "options": options}
    warning = typed_value_warning(raw)
    assert warning is not None and "needs_text" in warning
    assert any("needs_text" in w for w in cut_warnings(raw))
    options[0]["needs_text"] = True
    assert typed_value_warning(raw) is None


_PERSONAS = __import__("pathlib").Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona"


@pytest.mark.parametrize("slug", ["ctem-threat-response-orchestrator", "ctem-vuln-prioritization-orchestrator"])
def test_seeded_owner_notice_gate_carries_no_recommendation(slug: str) -> None:
    text = (_PERSONAS / f"{slug}.md").read_text(encoding="utf-8")
    assert 'its options "Sent" and "Not sent" and no recommendation' in text
    # #5396: the attestation form, never a recommended option, a refused card refiled in the same turn.
    assert 'with `ask.kind: "attestation"`' in text
    assert 'Never recommend "Sent" or any option to get the card accepted' in text
    assert "filed again in the same turn" in text


def test_seeded_loop_sets_needs_text_on_a_reading_and_no_recommendation() -> None:
    text = (_PERSONAS / "ctem-threat-response-orchestrator.md").read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if "needs_text: true" in line)
    assert "text_label" in line and "carries no `recommendation`" in line and "attestation" in line
    assert '`ask.kind: "attestation"`' in line


def test_a_word_type_that_asks_for_nothing_does_not_warn() -> None:
    raw = {
        "question": "Which type of asset is it?",
        "options": [{"key": "a", "label": "Server"}, {"key": "b", "label": "Laptop"}],
    }
    assert typed_value_warning(raw) is None
