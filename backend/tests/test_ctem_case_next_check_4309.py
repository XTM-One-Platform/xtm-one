"""#4309: a case deferred on a loop reminder says what it waits for and when the loop looks again.

``with_next_check`` adds ``next_check`` (``{kind: "time", due_at, action, after_sla}``) to each
open case row with an armed ``ctem-loop-reminder:<case>`` timer, next to the gate wait. A case
with no reminder is unchanged (the stall rules apply), and a reminder due after the SLA says so.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.services import ctem_case_stall as stall

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows


class _Db:
    """Answers the armed-reminder read with the rows given; counts the reads."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.reads = 0

    async def execute(self, _statement: Any) -> _Result:
        self.reads += 1
        return _Result(self.rows)


class _Broken:
    async def execute(self, _statement: Any) -> Any:
        raise RuntimeError("down")


def _id() -> str:
    return str(uuid.uuid4())


async def test_an_analyzing_case_with_an_armed_reminder_serves_its_due_time_and_action() -> None:
    case = _id()
    due = NOW + timedelta(days=2)
    db = _Db([(f"ctem-loop-reminder:{case}", due, {"action": "read the next port scan results"})])
    rows: list[dict[str, Any]] = [
        {"id": case, "state": "analyzing", "sla_due_at": (NOW + timedelta(days=5)).isoformat()}
    ]
    await stall.with_next_check(db, rows)  # type: ignore[arg-type]
    assert rows[0]["next_check"] == {
        "kind": "time",
        "due_at": due.isoformat(),
        "action": "read the next port scan results",
        "after_sla": False,
    }


async def test_a_case_with_no_reminder_is_unchanged() -> None:
    case = _id()
    rows: list[dict[str, Any]] = [{"id": case, "state": "analyzing", "stalled_since": NOW.isoformat()}]
    await stall.with_next_check(_Db([]), rows)  # type: ignore[arg-type]
    assert rows == [{"id": case, "state": "analyzing", "stalled_since": NOW.isoformat()}]


async def test_a_reminder_due_after_the_sla_is_flagged() -> None:
    case = _id()
    due = NOW + timedelta(days=3)
    db = _Db([(f"ctem-loop-reminder:{case}", due, {"note": "re-read the scan"})])
    rows: list[dict[str, Any]] = [
        {"id": case, "state": "analyzing", "sla_due_at": (NOW + timedelta(days=1)).isoformat()}
    ]
    await stall.with_next_check(db, rows)  # type: ignore[arg-type]
    assert rows[0]["next_check"]["after_sla"] is True
    assert rows[0]["next_check"]["action"] == "re-read the scan"


async def test_the_earliest_reminder_wins_and_legacy_prefixes_count() -> None:
    case = _id()
    early, late = NOW + timedelta(hours=4), NOW + timedelta(days=1)
    db = _Db(
        [
            (f"ctem-loop-reminder:{case}", late, {"action": "late"}),
            (f"ctem-gate-watch:{case}", early, {"action": "early"}),
        ]
    )
    rows: list[dict[str, Any]] = [{"id": case, "state": "remediating"}]
    await stall.with_next_check(db, rows)  # type: ignore[arg-type]
    assert rows[0]["next_check"]["due_at"] == early.isoformat()
    assert rows[0]["next_check"]["action"] == "early"


async def test_closed_rows_and_no_ids_read_nothing() -> None:
    db = _Db([])
    rows: list[dict[str, Any]] = [{"id": _id(), "state": "resolved"}, {"id": "not-a-uuid", "state": "analyzing"}]
    await stall.with_next_check(db, rows)  # type: ignore[arg-type]
    assert db.reads == 0
    assert all("next_check" not in row for row in rows)


async def test_an_unreadable_reminder_read_leaves_the_rows_as_they_are() -> None:
    rows: list[dict[str, Any]] = [{"id": _id(), "state": "analyzing"}]
    await stall.with_next_check(_Broken(), rows)  # type: ignore[arg-type]
    assert "next_check" not in rows[0]


def test_the_action_is_read_from_action_then_note_and_capped() -> None:
    assert stall.reminder_action({"action": "  read\n the  scan ", "note": "other"}) == "read the scan"
    assert stall.reminder_action({"action": "", "note": "the note"}) == "the note"
    assert stall.reminder_action({"other": "x"}) is None
    assert stall.reminder_action("not a dict") is None
    long = stall.reminder_action({"action": "x" * 500})
    assert long is not None and len(long) == stall.NEXT_CHECK_ACTION_MAX and long.endswith("...")


def test_next_check_needs_a_due_time() -> None:
    assert stall.next_check_of(None, {"action": "a"}) is None
    naive = datetime(2026, 12, 10, 9, 0)
    check = stall.next_check_of(naive, {}, None)
    assert check == {
        "kind": "time",
        "due_at": naive.replace(tzinfo=UTC).isoformat(),
        "action": None,
        "after_sla": False,
    }
