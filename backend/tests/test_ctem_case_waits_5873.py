"""A case that waits on a person has a card, and a far reminder never hides it from the stall sweep (#5873).

Three rules:

- A case note an agent writes that says the next step waits for a person is refused while no open
  ``needs_human`` ``ctem:`` item of the case exists: the loop run files the card or fails visibly.
- A loop reminder counts as a wait only when due on or before the case's ``sla_due_at``.
- ``waiting_on`` ends when a later state move takes the case out of the wait (a failed re-test).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.services import ctem_case_audit as audit
from app.services import ctem_case_loop as loop
from app.services import ctem_case_stall as stall
from app.services import ctem_cases_view as view_of
from app.services import ctem_gate_order as gate_order

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
CASE = str(uuid.UUID(int=7))
PERSON = str(uuid.UUID(int=1))
NOTE = (
    "Next step: extend the existing ticket for the 4 devices. This goes through the mobilization decision, "
    "which waits for a person."
)


# --- 1. An announced decision comes with its card --------------------------------------------------


def test_a_note_announcing_a_person_with_no_card_is_refused() -> None:
    refusal = gate_order.announced_wait_refusal(NOTE, CASE, set())
    assert refusal is not None
    assert f"ctem:mobilize:{CASE}" in refusal and "nothing was written" in refusal


@pytest.mark.parametrize(
    "note",
    [
        "The close waits on a decider.",
        "Waiting for the approver before the launch.",
        "This WAITS FOR A HUMAN.",
    ],
)
def test_every_wording_of_a_person_wait_is_read(note: str) -> None:
    assert gate_order.announced_wait_refusal(note, CASE, set()) is not None


def test_a_note_announcing_a_person_passes_once_the_card_is_open() -> None:
    assert gate_order.announced_wait_refusal(NOTE, CASE, {f"ctem:mobilize:{CASE}"}) is None


def test_another_cases_card_does_not_count() -> None:
    other = str(uuid.UUID(int=8))
    assert gate_order.announced_wait_refusal(NOTE, CASE, {f"ctem:mobilize:{other}"}) is not None


@pytest.mark.parametrize("note", ["Re-test passed; the case closes.", "", None, "The ticket waits on the vendor."])
def test_a_note_without_a_person_wait_is_never_refused(note: object) -> None:
    assert gate_order.announced_wait_refusal(note, CASE, set()) is None


# --- 2. A reminder past the SLA is no wait ---------------------------------------------------------


class _Rows(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Session:
    def __init__(self) -> None:
        self.statements: list[object] = []
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def execute(self, statement: object) -> SimpleNamespace:
        self.statements.append(statement)
        return SimpleNamespace(scalars=lambda: _Rows())


@pytest.mark.asyncio
async def test_the_reminder_wait_is_bounded_by_the_case_sla() -> None:
    from sqlalchemy.dialects import postgresql

    db = _Session()
    await stall.sweep_stalled(cast("AsyncSession", db), events=loop.PendingEvents(), now=NOW)
    sql = str(cast("Any", db.statements[0]).compile(dialect=postgresql.dialect()))
    where, _, _ = sql.partition(" ORDER BY ")
    timers = where[where.index("platform_timers") :]
    # The reminder clause compares its due time with the case's SLA; a case with no SLA keeps any reminder.
    assert "platform_timers.due_at <= ctem_cases.sla_due_at" in timers
    assert "ctem_cases.sla_due_at IS NULL" in timers


# --- 3. A state move out of the wait ends it -------------------------------------------------------


def _event(kind: str, minutes: int, *, from_value: str | None = None, to_value: str | None = None, reason: Any = None):
    return SimpleNamespace(
        case_id=uuid.UUID(CASE),
        kind=kind,
        at=NOW + timedelta(minutes=minutes),
        actor="agent-run",
        from_value=from_value,
        to_value=to_value,
        reason=reason,
        issue=None,
        evidence=None,
    )


def _served(events: list[Any]) -> list[dict[str, Any]]:
    return [view_of._event(row, view_of.ViewerView()) for row in events]


def test_a_failed_retest_after_the_wait_leaves_nobody_waited_on() -> None:
    events = [
        _event("gate", 0, from_value="ctem.mobilize", to_value="waited", reason=PERSON),
        _event("state", 1, from_value="remediating", to_value="waiting_decision", reason="waits on a person at gate"),
        _event("state", 5, from_value="waiting_decision", to_value="validating", reason="ticket done"),
        _event("state", 9, from_value="validating", to_value="remediating", reason="re-test failed"),
    ]
    assert audit.position(events, PERSON)["waiting_on"] is None
    assert audit.open_wait(_served(events), PERSON) is None


def test_a_hand_park_moved_out_since_is_no_wait() -> None:
    events = [
        _event("state", 0, from_value="triaged", to_value="waiting_decision", reason="by hand"),
        _event("state", 3, from_value="waiting_decision", to_value="remediating", reason="by hand"),
    ]
    assert audit.position(events, PERSON)["waiting_on"] is None
    assert audit.open_wait(_served(events), PERSON) is None


def test_an_open_gate_still_waits_while_the_case_stays_parked() -> None:
    events = [
        _event("state", 0, from_value="validating", to_value="remediating", reason="re-test failed"),
        _event("gate", 2, from_value="ctem.mobilize", to_value="waited", reason=PERSON),
        _event("state", 3, from_value="remediating", to_value="waiting_decision", reason="waits on a person at gate"),
    ]
    wait = audit.position(events, PERSON)["waiting_on"]
    assert wait is not None and wait["gate"] == "ctem.mobilize" and wait["by"] == PERSON
    assert audit.open_wait(_served(events), PERSON) == wait
