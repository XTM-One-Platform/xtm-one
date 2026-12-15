"""A kept answer is never a dead end (#5447).

A ``keeps_waiting`` answer (an execution fault's ``route``, a grouped decision's
``Later``) takes the card off the person's lists until its agent asks again.
When nothing asks again, the backstop gives the card back after
``KEPT_ANSWER_BACKSTOP_DAYS``; an item waiting on a repair item is left to the
dependency sweep.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.services.work_item import (KEPT_ANSWER_BACKSTOP_DAYS,
                                    kept_answer_expired)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
_OLD = NOW - timedelta(days=KEPT_ANSWER_BACKSTOP_DAYS, minutes=1)


def _item(**fields: Any) -> SimpleNamespace:
    base = {
        "status": "blocked",
        "needs_human": True,
        "blocked_on": None,
        "payload": {"answer": {"option": "later"}},
        "ask": {
            "question": "?",
            "options": [{"key": "approve_all"}, {"key": "later", "keeps_waiting": True}],
        },
        "last_activity_at": _OLD,
    }
    base.update(fields)
    return SimpleNamespace(**base)


def test_a_kept_answer_with_nothing_new_for_the_backstop_days_comes_back() -> None:
    assert kept_answer_expired(_item(), NOW) is True


def test_a_recent_kept_answer_stays_off_the_list() -> None:
    assert kept_answer_expired(_item(last_activity_at=NOW - timedelta(hours=2)), NOW) is False


def test_an_answer_that_does_not_keep_waiting_is_not_the_backstop_s() -> None:
    assert kept_answer_expired(_item(payload={"answer": {"option": "approve_all"}}), NOW) is False
    assert kept_answer_expired(_item(payload={}), NOW) is False


def test_an_item_waiting_on_a_repair_is_left_to_the_dependency_sweep() -> None:
    assert kept_answer_expired(_item(blocked_on=["c0ffee00-0000-4000-8000-000000000000"]), NOW) is False


def test_a_finished_or_released_item_is_never_touched() -> None:
    assert kept_answer_expired(_item(status="done"), NOW) is False
    assert kept_answer_expired(_item(needs_human=None), NOW) is False


def test_a_naive_last_activity_reads_as_utc() -> None:
    assert kept_answer_expired(_item(last_activity_at=_OLD.replace(tzinfo=None)), NOW) is True
