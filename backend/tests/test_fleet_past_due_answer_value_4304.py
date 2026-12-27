"""#4304: a fleet health past_due card's "new due date" answer carries its date.

The card's options carry their value ("New due date: +7 days"); the platform
reads the date from the option or the answer's text into
``payload.answer.past_due`` and the "Fleet health answered" listener sets it on
the overdue item. An answer that asks for a new due date but names none is
marked ``missing``: the card goes back to its owner, never completed done.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast

from app.models.fleet import Fleet
from app.services import fleet_health_cards as cards
from app.services.fleets import fleet_health_answered_prompt, fleet_past_due_prompt

_NOW = datetime(2026, 12, 8, 14, 0, tzinfo=UTC)
_KEY = f"fleet-health:{uuid.uuid4()}:past_due:{uuid.uuid4()}"


def _fleet() -> Fleet:
    return cast(Fleet, SimpleNamespace(name="ops", id=uuid.uuid4()))


# -- The value an answer carries ------------------------------------------------------


def test_a_plus_seven_days_option_sets_the_date_seven_days_after_the_answer() -> None:
    fields = cards.past_due_answer_fields(_KEY, "New due date: +7 days", None, answered_at=_NOW)
    assert fields == {"due_at": (_NOW + timedelta(days=7)).isoformat()}


def test_every_offered_option_resolves_to_its_date() -> None:
    for days in (3, 7, 14):
        due = cards.past_due_answer_due_at(f"New due date: +{days} days", None, answered_at=_NOW)
        assert due == _NOW + timedelta(days=days)


def test_a_date_written_in_the_text_is_read() -> None:
    due = cards.past_due_answer_due_at("New due date", "move it to 2026-12-20", answered_at=_NOW)
    assert due == datetime(2026, 12, 20, 23, 59, 59, tzinfo=UTC)
    timed = cards.past_due_answer_due_at(None, "2026-12-20 09:30", answered_at=_NOW)
    assert timed == datetime(2026, 12, 20, 9, 30, tzinfo=UTC)


def test_a_number_of_days_in_the_text_is_read() -> None:
    due = cards.past_due_answer_due_at("Keep it and give it a new due date", "10 days", answered_at=_NOW)
    assert due == _NOW + timedelta(days=10)


def test_a_new_due_date_without_a_readable_date_is_missing() -> None:
    for text in (None, "next sprint"):
        fields = cards.past_due_answer_fields(_KEY, "Nouvelle date", text, option="due_date", answered_at=_NOW)
        assert fields == {"missing": "due date"}


def test_the_option_key_carries_the_days_whatever_its_label_says() -> None:
    for option, days in (("due_date_3", 3), ("due_date_7", 7), ("DUE_DATE_14", 14)):
        fields = cards.past_due_answer_fields(_KEY, "Nouvelle date", None, option=option, answered_at=_NOW)
        assert fields == {"due_at": (_NOW + timedelta(days=days)).isoformat()}
    typed = cards.past_due_answer_fields(_KEY, "Another date", "10 days", option="due_date", answered_at=_NOW)
    assert typed == {"due_at": (_NOW + timedelta(days=10)).isoformat()}
    for option in ("due_date_0", "due_date_999", "due_date_soon"):
        fields = cards.past_due_answer_fields(_KEY, "Another date", None, option=option, answered_at=_NOW)
        assert fields == {"missing": "due date"}
    assert cards.past_due_answer_fields(_KEY, "New owner: Desk", "2 days", option="owner", answered_at=_NOW) == {}


def test_a_date_in_the_past_or_too_far_is_no_answer() -> None:
    assert cards.past_due_answer_due_at(None, "2026-12-01", answered_at=_NOW) is None
    assert cards.past_due_answer_due_at(None, "2029-01-01", answered_at=_NOW) is None
    fields = cards.past_due_answer_fields(_KEY, "New due date", "2026-12-01", option="due_date", answered_at=_NOW)
    assert fields == {"missing": "due date"}


def test_other_answers_and_other_cards_carry_nothing() -> None:
    assert cards.past_due_answer_fields(_KEY, "Cancel the item", None, answered_at=_NOW) == {}
    assert cards.past_due_answer_fields(_KEY, "New owner: Desk", None, answered_at=_NOW) == {}
    other = f"fleet-health:{uuid.uuid4()}"
    assert cards.past_due_answer_fields(other, "New due date: +7 days", None, answered_at=_NOW) == {}
    assert cards.past_due_answer_fields(None, "New due date: +7 days", None, answered_at=_NOW) == {}
    assert cards.is_past_due_card(_KEY) and not cards.is_past_due_card(other)


def test_the_text_is_read_for_a_date_only_under_the_new_due_date_option() -> None:
    assert cards.past_due_answer_fields(_KEY, "Cancel the item", "the deadline passed", answered_at=_NOW) == {}
    assert cards.past_due_answer_fields(_KEY, "New owner: Desk", "Desk, 2 days", answered_at=_NOW) == {}
    fields = cards.past_due_answer_fields(_KEY, None, "2 days", answered_at=_NOW)
    assert fields == {"due_at": (_NOW + timedelta(days=2)).isoformat()}
    # Without an option, a text that names no date carries nothing: the listener reads the answer itself.
    assert cards.past_due_answer_fields(_KEY, None, "the deadline passed", answered_at=_NOW) == {}


# -- The seeded prompts ---------------------------------------------------------------


def test_the_past_due_card_offers_options_that_carry_their_value() -> None:
    prompt = fleet_past_due_prompt(_fleet())
    for days in (3, 7, 14):
        assert f"'New due date: +{days} days'" in prompt
        assert f"due_date_{days}" in prompt
    assert "Never an option that needs a value the card does not carry." in prompt
    # The listener itself still never invents a date.
    assert "Never set a due date of your own." in prompt


def test_the_answered_listener_applies_the_due_date_and_reads_it_back() -> None:
    prompt = fleet_health_answered_prompt(_fleet())
    assert "payload.answer.past_due.due_at" in prompt
    assert "update_work_item(due_at) on the overdue item" in prompt
    assert "'due date moved to '" in prompt
    assert "new owner: set owner_agent_id" in prompt
    assert "complete the overdue item cancelled" in prompt


def test_an_answer_that_cannot_be_applied_never_completes_the_card_done() -> None:
    prompt = fleet_health_answered_prompt(_fleet())
    assert "payload.answer.past_due.missing" in prompt
    assert "never complete the card done" in prompt
    assert "needs_human true and an ask whose question names the missing value" in prompt
    # The #3820 re-read still comes first.
    assert prompt.index("re-read with get_work_item") < prompt.index("payload.answer.past_due.due_at")
