# SPDX-License-Identifier: Apache-2.0

"""A ticket status sync never moves a case out of ``waiting_decision`` while a person's gate is open (#4974).

The remediation ticket of a case waiting on ``ctem.remediation.decision`` is reopened in the
ticketing system: the ``ticket`` event is recorded, the case stays where the gate parked it,
and the gate's answer (read by the Gate answered run, #1675) sets the next state.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_status as status
from app.services.ctem.cases import ticket_record
from app.services.ctem.decisions import gate_order as ctem_gate_order

AGENT = str(uuid.uuid4())
T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
GATE = "ctem.remediation.decision"


class _Recorder:
    """The session the writers add to, answering the open gate items read with *open_keys*."""

    def __init__(self, open_keys: list[str] | None = None) -> None:
        self.rows: list[Any] = []
        self.open_keys = open_keys or []
        self.reads = 0

    def add(self, row: Any) -> None:
        self.rows.append(row)

    async def execute(self, _statement: Any) -> Any:
        self.reads += 1
        keys = self.open_keys

        class _Result:
            def scalars(self) -> Any:
                class _Scalars:
                    def all(self) -> list[str]:
                        return list(keys)

                return _Scalars()

        return _Result()

    def kinds(self, kind: str) -> list[CtemCaseEvent]:
        return [r for r in self.rows if isinstance(r, CtemCaseEvent) and r.kind == kind]


def _case(state: str, **over: Any) -> CtemCase:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "state": state,
        "state_since": T0,
        "tickets": [],
        "validations": [],
        "validation_plan": True,
        "accepted_reason": None,
        "accepted_until": None,
    }
    fields.update(over)
    case = CtemCase()
    for key, value in fields.items():
        setattr(case, key, value)
    return case


def _done_ticket() -> list[dict[str, Any]]:
    return [{"integration": "jira", "key": "SEC-1", "url": None, "status": "done", "at": T0.isoformat()}]


def test_after_ticket_never_leaves_waiting_decision_under_an_open_gate() -> None:
    case = _case("waiting_decision")
    assert status.after_ticket(case, T0, status="open", actor="system", gated=True) is None
    assert case.state == "waiting_decision"
    assert status.after_ticket(case, T0, status="in_progress", actor="system", gated=True) is None
    assert case.state == "waiting_decision"


def test_a_reopened_ticket_under_an_open_gate_is_recorded_and_the_case_stays() -> None:
    case = _case("waiting_decision", tickets=_done_ticket())
    db = _Recorder(open_keys=[f"{GATE}:{case.id}"])
    gated = asyncio.run(ctem_gate_order.waits_on_gate(db, case))
    assert gated is True
    ticket_record.record_ticket(
        cast(Any, db), case, integration="jira", key="SEC-1", status="open", now=T0 + timedelta(hours=1), gated=gated
    )
    assert case.state == "waiting_decision"
    tickets = db.kinds("ticket")
    assert [(t.from_value, t.to_value) for t in tickets] == [("done", "open")]
    assert db.kinds("state") == []
    assert case.tickets[-1]["status"] == "open"


def test_a_ticket_going_open_on_a_case_with_no_gate_still_moves_it_to_remediating() -> None:
    case = _case("analyzing")
    db = _Recorder()
    gated = asyncio.run(ctem_gate_order.waits_on_gate(db, case))
    assert gated is False
    assert db.reads == 0
    ticket_record.record_ticket(
        cast(Any, db), case, integration="jira", key="SEC-1", status="open", now=T0, gated=gated
    )
    assert case.state == "remediating"
    assert [(r.from_value, r.to_value) for r in db.kinds("state")] == [("analyzing", "remediating")]


def test_after_the_gate_is_answered_a_later_ticket_sync_behaves_as_today() -> None:
    """The answer closes the decision item; the run sets the state; the next ticket move follows the usual rules."""
    case = _case("waiting_decision", tickets=_done_ticket())
    db = _Recorder(open_keys=[])
    gated = asyncio.run(ctem_gate_order.waits_on_gate(db, case))
    assert gated is False
    ticket_record.record_ticket(
        cast(Any, db), case, integration="jira", key="SEC-1", status="open", now=T0, gated=gated
    )
    assert case.state == "remediating"
    # The Gate answered run moved it on; a ticket done with a re-test plan hands it to validation.
    case2 = _case("remediating", tickets=[{**_done_ticket()[0], "status": "in_progress"}])
    db2 = _Recorder()
    ticket_record.record_ticket(
        cast(Any, db2),
        case2,
        integration="jira",
        key="SEC-1",
        status="done",
        now=T0,
        gated=asyncio.run(ctem_gate_order.waits_on_gate(db2, case2)),
    )
    assert case2.state == "validating"


def test_waiting_decision_reached_without_a_gate_keeps_the_move() -> None:
    """A hand move to waiting_decision with no open decision item: an active ticket still moves the case on."""
    case = _case("waiting_decision")
    assert status.after_ticket(case, T0, status="open", actor="system", gated=False) is not None
    assert case.state == "remediating"


@pytest.mark.asyncio
async def test_a_linked_reopen_under_an_open_gate_records_the_new_ticket_and_the_case_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``on_reopen: linked`` opens a new ticket for a failed re-test; under the open gate the case stays put."""
    from app.services.ctem.ticketing import ticketing as tk
    from app.services.organization.profile import TicketingSync
    from tests.test_ctem_ticketing import NOW, SYNC, FakeAdapter, FakeSession
    from tests.test_ctem_ticketing import _case as _ticketing_case

    db: Any = FakeSession()
    adapter: Any = FakeAdapter()
    case = _ticketing_case()
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    case.state = "resolved"
    await tk.push_case_state(db, case, adapter, SYNC, now=NOW)
    case.state = "waiting_decision"
    case.validations = [{"result": "failed", "at": (NOW + timedelta(hours=1)).isoformat()}]
    ticket = tk.managed_ticket(case)
    assert ticket is not None and tk.needs_reopen(case, ticket)

    async def _open_gate(_db: Any, _case: Any) -> bool:
        return True

    monkeypatch.setattr(ctem_gate_order, "waits_on_gate", _open_gate)
    outcome = await tk.push_case_state(
        db, case, adapter, TicketingSync(on_reopen="linked"), now=NOW + timedelta(hours=2)
    )

    assert outcome.created and adapter.created == 2
    assert case.state == "waiting_decision"
    assert any(row.kind == "ticket" for row in db.added if isinstance(row, CtemCaseEvent))
    assert not any(
        row.kind == "state" and row.to_value == "remediating" for row in db.added if isinstance(row, CtemCaseEvent)
    )
