"""No decision stays stuck in a person's bell (#5999).

- A work item decision row whose ask lost its options shows the item's options
  (the bell and Waiting for me read the decision row, the card the item).
- A to-do of the person past its due date asks no decision: the bell never
  titles it "Decision needed" and it is no awaited answer.
- An agent may not park an unowned dated item that asks nothing in a person's
  queue: the write is refused with the fix named.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services import notification_feed as feed
from app.services.decision_inbox import SourceNames, present, row_ask
from app.services.work_item import UNANSWERABLE_TODO_MESSAGE, refuse_unanswerable_person_todo

OPTIONS = [
    {"key": "A", "label": "Remove the archives", "effect": "The case closes."},
    {"key": "B", "label": "Upgrade the copies", "effect": "A ticket is filed."},
    {"key": "C", "label": "Keep as is", "effect": "The risk is accepted."},
]
ITEM_ASK = {"question": "What to do with the archives?", "context": "Three copies.", "options": OPTIONS, "recommendation": "B"}


def test_a_row_ask_without_options_takes_the_items_options() -> None:
    shown = row_ask({"question": "What to do with the archives?"}, ITEM_ASK)
    assert [o["key"] for o in shown["options"]] == ["A", "B", "C"]
    assert shown["recommendation"] == "B"


def test_a_row_ask_with_its_own_options_keeps_them() -> None:
    own = {"question": "Folded card", "options": [{"key": "X", "label": "X"}, {"key": "Y", "label": "Y"}], "recommendation": "X"}
    assert row_ask(own, ITEM_ASK) == own


def test_a_row_ask_with_no_item_ask_is_unchanged() -> None:
    assert row_ask({"question": "Q"}, None) == {"question": "Q"}
    assert row_ask(None, None) == {}


def _row(source_type: str, ask: dict) -> SimpleNamespace:
    return SimpleNamespace(
        source_type=source_type,
        source_id=uuid.uuid4(),
        kind="work_item",
        ask=ask,
        created_at=None,
        deadline=None,
    )


def test_the_inbox_row_of_a_refiled_card_shows_every_stored_option() -> None:
    """A card re-filed after its first filing: the decision row and the item ask differ (#5999 acceptance)."""
    row = _row("work_item", {"question": "What to do with the archives?"})
    shown = present(row, SourceNames(origin="Archive gate", item_ask=ITEM_ASK))  # type: ignore[arg-type]
    assert [o["key"] for o in shown["ask"]["options"]] == ["A", "B", "C"]
    assert shown["ask"]["recommendation"] == "B"


def test_a_run_row_never_reads_an_item_ask() -> None:
    row = _row("run", {"question": "Go?"})
    shown = present(row, SourceNames(item_ask=ITEM_ASK))  # type: ignore[arg-type]
    assert "options" not in shown["ask"]


ITEM_ID = "8d2c3f1e-1111-4a5b-9c7d-2e3f4a5b6c7d"


def test_a_past_due_todo_is_no_decision_in_the_bell() -> None:
    entry = feed.present_waiting_work_item(
        {"id": ITEM_ID, "title": "SLA breach: Upgrade Microsoft Windows", "question": None, "needs_human": False}
    )
    assert entry is not None
    assert entry.title == "Past due: SLA breach: Upgrade Microsoft Windows"
    assert "Decision needed" not in entry.title
    assert entry.awaiting_answer is False


def test_a_needs_human_row_stays_a_decision() -> None:
    entry = feed.present_waiting_work_item({"id": ITEM_ID, "title": "Pick", "question": "A or B?", "needs_human": True})
    assert entry is not None
    assert (entry.title, entry.awaiting_answer) == ("A or B?", True)


def test_an_agent_may_not_park_an_unanswerable_dated_todo() -> None:
    with pytest.raises(ValueError) as refused:
        refuse_unanswerable_person_todo(needs_human=None, owner_agent_id=None, status="open", due_at="2026-12-18T00:00:00Z")
    assert UNANSWERABLE_TODO_MESSAGE in str(refused.value)
    assert "needs_human" in str(refused.value) and "owner_agent_id" in str(refused.value)


@pytest.mark.parametrize(
    "fields",
    [
        {"needs_human": True, "owner_agent_id": None, "status": "open", "due_at": "2026-12-18T00:00:00Z"},
        {"needs_human": None, "owner_agent_id": uuid.uuid4(), "status": "open", "due_at": "2026-12-18T00:00:00Z"},
        {"needs_human": None, "owner_agent_id": None, "status": "open", "due_at": None},
        {"needs_human": None, "owner_agent_id": None, "status": "done", "due_at": "2026-12-18T00:00:00Z"},
    ],
)
def test_a_decision_an_owned_item_or_an_undated_one_is_accepted(fields: dict) -> None:
    refuse_unanswerable_person_todo(**fields)


def test_a_blocked_item_waiting_on_work_is_accepted() -> None:
    refuse_unanswerable_person_todo(
        needs_human=None, owner_agent_id=None, status="open", due_at="2026-12-18T00:00:00Z", blocked=True
    )
