"""A due date set on a decision work item reaches its card deadline (#2924)."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from typing import Any

from app.models.decision_hooks import deadline_of, work_item_transition
from app.services import work_item as wi
from app.services.decision_ask import (ask_lines, ask_with_due_deadline,
                                       normalize_ask)

SLA = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _ask() -> dict[str, Any]:
    ask = normalize_ask(
        {
            "question": "Patch the exposed gateway now or accept the risk until the window?",
            "context": "The case SLA is the deadline.",
            "options": [{"key": "A", "label": "Patch now"}, {"key": "B", "label": "Accept until the window"}],
            "recommendation": "A",
            "deadline": SLA.isoformat(),
        }
    )
    assert ask is not None
    return ask


def test_an_earlier_due_date_becomes_the_deadline() -> None:
    ask, warning = ask_with_due_deadline(_ask(), SLA - timedelta(hours=4))
    assert warning is None
    assert deadline_of(ask) == SLA - timedelta(hours=4)
    assert f"    - answer needed by {(SLA - timedelta(hours=4)).isoformat()}" in ask_lines(ask)


def test_a_later_due_date_keeps_the_sla_and_warns() -> None:
    ask, warning = ask_with_due_deadline(_ask(), SLA + timedelta(hours=4))
    assert deadline_of(ask) == SLA
    assert warning is not None and SLA.isoformat() in warning and "later" in warning


def test_a_written_later_deadline_brought_back_to_due_at_warns() -> None:
    # An ask-only write whose ask.deadline is later than the stored due_at.
    ask, warning = ask_with_due_deadline(_ask(), SLA - timedelta(hours=4), deadline_written=True)
    assert deadline_of(ask) == SLA - timedelta(hours=4)
    assert warning is not None and SLA.isoformat() in warning and "due_at" in warning


def test_update_flags_an_ask_only_deadline_write() -> None:
    assert "deadline_written=deadline_written" in inspect.getsource(wi.update_work_item)


def test_the_same_due_date_changes_nothing() -> None:
    original = _ask()
    ask, warning = ask_with_due_deadline(original, SLA)
    assert ask is original and warning is None


def test_an_ask_without_deadline_keeps_the_due_date_fallback() -> None:
    original = {k: v for k, v in _ask().items() if k != "deadline"}
    ask, warning = ask_with_due_deadline(original, SLA - timedelta(hours=4))
    assert ask is original and warning is None and "deadline" not in ask


def test_no_due_date_or_no_ask_is_left_alone() -> None:
    assert ask_with_due_deadline(_ask(), None) == (_ask(), None)
    assert ask_with_due_deadline(None, SLA) == (None, None)


def test_the_rewritten_ask_reasks_the_open_decision() -> None:
    # The update path rewrites item.ask while the item keeps waiting: the hook
    # carries the new ask and its deadline onto the open decision row.
    assert work_item_transition(True, True, answer=None, ask_changed=True) == ("reask",)


def test_both_write_paths_apply_the_due_deadline() -> None:
    for fn in (wi.create_work_item, wi.update_work_item):
        assert "ask_with_due_deadline" in inspect.getsource(fn)
