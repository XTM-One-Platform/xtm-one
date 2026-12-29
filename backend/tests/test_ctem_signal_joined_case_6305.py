"""A signal that joined a case open for days carries its own join time (#6305).

``ctem_signals.case_progress`` adds ``joined_at`` (the signal member's earliest ``signal`` event on
the case) and ``case_opened_at`` (the case's opening), so the loop trace tells the stages the case
reached before this signal from the ones it reached after, and never draws the case's earlier dates
as the signal's own.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import ctem_signals as signals
from app.services.ctem.signals.case_link import SIGNAL_HELD_ACCEPTED, SIGNAL_HELD_CLOSED

OPENED = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
JOINED = datetime(2026, 12, 20, 7, 32, tzinfo=UTC)
MEMBER = "signal:11111111-2222-3333-4444-555555555555"


def _case() -> SimpleNamespace:
    return SimpleNamespace(
        state="remediating", resolution_kind=None, created_at=OPENED, state_since=OPENED + timedelta(days=6)
    )


def _history() -> list[SimpleNamespace]:
    return [
        SimpleNamespace(kind="state", to_value="analyzing", issue=None, at=OPENED + timedelta(days=2)),
        SimpleNamespace(kind="validation", to_value="exposed", issue=None, at=OPENED + timedelta(days=2, hours=1)),
        SimpleNamespace(kind="state", to_value="waiting_decision", issue=None, at=OPENED + timedelta(days=3)),
        SimpleNamespace(kind="state", to_value="remediating", issue=None, at=OPENED + timedelta(days=6)),
        SimpleNamespace(kind="signal", to_value=None, issue="signal:other", at=OPENED),
        SimpleNamespace(kind="signal", to_value=None, issue=MEMBER, at=JOINED),
    ]


def test_a_signal_joining_a_case_open_for_days_carries_its_own_join_time() -> None:
    progress = signals.case_progress(_case(), _history(), member=MEMBER)
    assert progress["joined_at"] == JOINED.isoformat()
    assert progress["case_opened_at"] == OPENED.isoformat()
    # Every stage the case reached is earlier than the join: the trace reads them as the case's.
    assert all(datetime.fromisoformat(at) < JOINED for at in progress["reached"].values() if at)


def test_the_earliest_signal_event_is_the_join_and_another_member_never_counts() -> None:
    rejoin = SimpleNamespace(kind="signal", to_value=None, issue=MEMBER, at=JOINED + timedelta(days=1))
    progress = signals.case_progress(_case(), [*_history(), rejoin], member=MEMBER)
    assert progress["joined_at"] == JOINED.isoformat()
    other = signals.case_progress(_case(), _history(), member="signal:absent")
    assert other["joined_at"] is None


@pytest.mark.parametrize("held", [SIGNAL_HELD_CLOSED, SIGNAL_HELD_ACCEPTED])
def test_a_hold_before_the_join_is_not_the_join_and_a_hold_alone_has_none(held: str) -> None:
    hold = SimpleNamespace(kind="signal", to_value=held, issue=MEMBER, at=JOINED - timedelta(hours=5))
    joined = signals.case_progress(_case(), [hold, *_history()], member=MEMBER)
    assert joined["joined_at"] == JOINED.isoformat()
    without_join = [e for e in _history() if e.issue != MEMBER]
    assert signals.case_progress(_case(), [hold, *without_join], member=MEMBER)["joined_at"] is None


def test_without_a_member_the_join_time_is_unknown_and_the_stages_are_unchanged() -> None:
    named = signals.case_progress(_case(), _history(), member=MEMBER)
    bare = signals.case_progress(_case(), _history())
    assert bare["joined_at"] is None
    assert {k: v for k, v in bare.items() if k != "joined_at"} == {k: v for k, v in named.items() if k != "joined_at"}
