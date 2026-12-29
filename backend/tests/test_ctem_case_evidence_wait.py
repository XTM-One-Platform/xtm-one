# SPDX-License-Identifier: Apache-2.0

"""A CTEM case parked on an open evidence request waits for a decision, never in Analyzing."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_status as status
from app.services.ctem.cases import evidence_waits, open_gates
from app.services.ctem.decisions import gate_order as order

_T0 = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
_WHAT = "Confirm tar is installed on build-01 at its source"


class _Db:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    def add(self, row: Any) -> None:
        self.rows.append(row)


def _session(db: _Db) -> AsyncSession:
    return cast(AsyncSession, db)


def _case(state: str = "analyzing") -> CtemCase:
    return CtemCase(id=uuid.uuid4(), state=state, state_since=_T0, title="tar", remediation_kind="upgrade")


def _request(case: CtemCase, what: str, to: str, at: datetime) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="agent", kind="evidence_request", at=at, to_value=to, reason=what)


def _states(db: _Db) -> list[tuple[str | None, str | None, str | None]]:
    return [(r.from_value, r.to_value, r.reason) for r in db.rows if r.kind == "state"]


def test_an_open_request_parks_a_case_in_scoping_on_the_person_asked() -> None:
    db, case = _Db(), _case("analyzing")
    evidence_waits.record_evidence_request(
        _session(db), case, {"what": _WHAT, "assets": "build-01"}, actor="agent", now=_T0, history=[]
    )
    assert case.state == "waiting_decision"
    assert _states(db) == [("analyzing", "waiting_decision", f"{status.EVIDENCE_WAIT_LEAD}{_WHAT}")]


def test_the_last_answer_returns_the_case_to_analysis() -> None:
    db, case = _Db(), _case("analyzing")
    evidence_waits.record_evidence_request(
        _session(db), case, {"what": _WHAT, "assets": "build-01"}, actor="agent", now=_T0, history=[]
    )
    history = list(db.rows)
    later = _T0 + timedelta(hours=2)
    evidence_waits.record_evidence_request(
        _session(db), case, {"what": _WHAT, "status": "answered"}, actor="agent", now=later, history=history
    )
    assert case.state == "analyzing"
    assert _states(db)[-1][:2] == ("waiting_decision", "analyzing")


def test_one_answer_of_two_open_requests_keeps_the_case_waiting() -> None:
    db, case = _Db(), _case("analyzing")
    evidence_waits.record_evidence_request(
        _session(db), case, {"what": _WHAT, "assets": "a"}, actor="agent", now=_T0, history=[]
    )
    evidence_waits.record_evidence_request(
        _session(db),
        case,
        {"what": "Confirm the version", "assets": "a"},
        actor="agent",
        now=_T0 + timedelta(minutes=1),
        history=list(db.rows),
    )
    evidence_waits.record_evidence_request(
        _session(db),
        case,
        {"what": _WHAT, "status": "answered"},
        actor="agent",
        now=_T0 + timedelta(minutes=2),
        history=list(db.rows),
    )
    assert case.state == "waiting_decision"


def test_a_case_waiting_on_a_gate_is_never_moved_by_an_answer() -> None:
    case = _case("waiting_decision")
    gate_move = CtemCaseEvent(
        case_id=case.id,
        actor="system",
        kind="state",
        at=_T0,
        to_value="waiting_decision",
        reason="waits on x at gate ctem.mobilize",
    )
    answered = _request(case, _WHAT, "answered", _T0 + timedelta(hours=1))
    assert not status.parked_on_evidence(case, [gate_move, answered])
    assert status.after_evidence_request(case, _T0, pending=[], parked=False, actor="system") is None
    assert case.state == "waiting_decision"


@pytest.mark.parametrize("state", ["remediating", "validating", "resolved"])
def test_a_request_past_scoping_never_moves_the_case(state: str) -> None:
    case = _case(state)
    assert status.after_evidence_request(case, _T0, pending=[_WHAT], parked=False, actor="system") is None
    assert case.state == state


def test_without_history_the_write_moves_nothing() -> None:
    db, case = _Db(), _case("analyzing")
    evidence_waits.record_evidence_request(
        _session(db), case, {"what": _WHAT, "assets": "build-01"}, actor="agent", now=_T0
    )
    assert case.state == "analyzing"
    assert _states(db) == []


def test_the_migration_parks_a_case_left_in_analyzing_and_resumes_an_answered_one() -> None:
    """The sweep's move (``_evidence_move``) from the whole history, as on the cases parked before the fix."""
    parked = _case("analyzing")
    move = evidence_waits._evidence_move(
        parked, [_request(parked, _WHAT, "open", _T0)], _T0 + timedelta(days=1), actor="system"
    )
    assert move is not None and parked.state == "waiting_decision"
    answered = _request(parked, _WHAT, "answered", _T0 + timedelta(days=2))
    back = evidence_waits._evidence_move(
        parked, [_request(parked, _WHAT, "open", _T0), move, answered], _T0 + timedelta(days=2), actor="system"
    )
    assert back is not None and parked.state == "analyzing"
    # Nothing to move: the sweep writes nothing the next hour.
    assert evidence_waits._evidence_move(parked, [answered], _T0 + timedelta(days=3), actor="system") is None


def test_the_reason_names_the_first_request_and_counts_the_rest() -> None:
    assert status.evidence_wait_reason([_WHAT, "b", "c"]) == f"{status.EVIDENCE_WAIT_LEAD}{_WHAT} (and 2 more)"


def test_a_parked_case_still_goes_to_no_close_gate() -> None:
    refusal = order.evidence_pending_refusal(open_gates.SCOPING_GATE, "waiting_decision", [_WHAT])
    assert refusal and "open evidence request" in refusal
    assert order.evidence_pending_refusal(open_gates.SCOPING_GATE, "waiting_decision", []) is None
