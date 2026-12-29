# SPDX-License-Identifier: Apache-2.0

"""An evidence request an agent of the fleet reads itself never parks a case on a decision (#4849).

The loop hands a read (a bound integration: Defender hunting, a device record) to a fleet member and
records the request ``reader: agent``: no person owes an answer, so the case stays in Analyzing with
the read as its wait (what, agent, next try). A request a person answers (``reader`` absent or
``person``) keeps parking the case in ``waiting_decision`` as before (#2798). The case sweep repairs
the cases an agent read parked before the fix, once.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_status as status
from app.services.ctem.cases import evidence_requests, evidence_waits, open_gates
from app.services.ctem.cases.cases import CaseRuleError
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.reporting import cases_view as view_of

_T0 = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
_READ = "Defender Advanced Hunting hits for the threat's indicators over 30 days"
_SCOPE = "all Defender-onboarded endpoints"
_AGENT = "Remediation Coordinator"
_NEXT = _T0 + timedelta(minutes=15)


class _Db:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    def add(self, row: Any) -> None:
        self.rows.append(row)


def _session(db: _Db) -> AsyncSession:
    return cast(AsyncSession, db)


def _case(state: str = "analyzing") -> CtemCase:
    return CtemCase(id=uuid.uuid4(), state=state, state_since=_T0, title="threat", remediation_kind="upgrade")


def _states(db: _Db) -> list[tuple[str | None, str | None, str | None]]:
    return [(r.from_value, r.to_value, r.reason) for r in db.rows if r.kind == "state"]


def _agent_request(**extra: Any) -> dict[str, Any]:
    return {
        "what": _READ,
        "assets": _SCOPE,
        "reader": "agent",
        "agent": _AGENT,
        "next_try_at": _NEXT.isoformat(),
        **extra,
    }


def _position(case: CtemCase, rows: list[Any]) -> dict[str, Any]:
    columns = [
        SimpleNamespace(
            kind=r.kind, from_value=r.from_value, to_value=r.to_value, reason=r.reason, actor=r.actor, at=r.at
        )
        for r in rows
    ]
    return view_of.case_position(columns, view_of.ViewerView(), None, state=case.state)


def test_an_agent_read_keeps_the_case_analyzing_and_exposes_the_wait() -> None:
    db, case = _Db(), _case("analyzing")
    evidence_waits.record_evidence_request(_session(db), case, _agent_request(), actor="agent", now=_T0, history=[])
    assert case.state == "analyzing"
    assert _states(db) == []
    request = next(r for r in db.rows if r.kind == "evidence_request")
    assert evidence_requests.evidence_reader(request.from_value) == {
        "reader": "agent",
        "agent": _AGENT,
        "next_try_at": _NEXT.isoformat(),
    }
    # The sweep writes nothing either: no "waits on evidence" move into waiting_decision.
    assert evidence_waits._evidence_move(case, list(db.rows), _T0 + timedelta(hours=1), actor="system") is None
    assert case.state == "analyzing"
    # The case API exposes the agent wait: the read, the agent, the next try.
    read = _position(case, db.rows)["evidence_read"]
    assert read == {"what": _READ, "agent": _AGENT, "next_try_at": _NEXT.isoformat(), "count": 1}


def test_recording_answered_clears_the_agent_wait() -> None:
    db, case = _Db(), _case("analyzing")
    evidence_waits.record_evidence_request(_session(db), case, _agent_request(), actor="agent", now=_T0, history=[])
    evidence_waits.record_evidence_request(
        _session(db),
        case,
        {"what": _READ, "status": "answered"},
        actor="agent",
        now=_T0 + timedelta(minutes=20),
        history=list(db.rows),
    )
    assert case.state == "analyzing"
    assert _position(case, db.rows)["evidence_read"] is None


@pytest.mark.parametrize("reader", [None, "person"])
def test_a_request_a_person_answers_still_parks_the_case(reader: str | None) -> None:
    db, case = _Db(), _case("analyzing")
    request: dict[str, Any] = {"what": _READ, "assets": _SCOPE}
    if reader:
        request["reader"] = reader
    evidence_waits.record_evidence_request(_session(db), case, request, actor="agent", now=_T0, history=[])
    assert case.state == "waiting_decision"
    assert _states(db) == [("analyzing", "waiting_decision", f"{status.EVIDENCE_WAIT_LEAD}{_READ}")]
    assert _position(case, db.rows)["evidence_read"] is None


def test_a_person_request_beside_an_agent_read_parks_on_the_person_only() -> None:
    db, case = _Db(), _case("analyzing")
    evidence_waits.record_evidence_request(_session(db), case, _agent_request(), actor="agent", now=_T0, history=[])
    evidence_waits.record_evidence_request(
        _session(db),
        case,
        {"what": "Confirm the owner of build-01", "assets": "build-01"},
        actor="agent",
        now=_T0 + timedelta(minutes=1),
        history=list(db.rows),
    )
    assert case.state == "waiting_decision"
    assert _states(db)[-1][2] == f"{status.EVIDENCE_WAIT_LEAD}Confirm the owner of build-01"


def test_the_sweep_repairs_a_case_an_agent_read_parked_before_the_fix_once() -> None:
    case = _case("waiting_decision")
    request = CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="evidence_request",
        at=_T0,
        from_value=evidence_requests.evidence_reader_value("agent", _AGENT, _NEXT.isoformat()),
        to_value="open",
        reason=_READ,
        evidence=_SCOPE,
    )
    parked = CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="state",
        at=_T0,
        from_value="analyzing",
        to_value="waiting_decision",
        reason=f"{status.EVIDENCE_WAIT_LEAD}{_READ}",
    )
    back = evidence_waits._evidence_move(case, [request, parked], _T0 + timedelta(hours=1), actor="system")
    assert back is not None and case.state == "analyzing"
    assert back.reason == f"{status.AGENT_READ_LEAD}{_READ} by {_AGENT}, next try {_NEXT.isoformat()}"
    # Idempotent: the next pass moves nothing.
    assert (
        evidence_waits._evidence_move(case, [request, parked, back], _T0 + timedelta(hours=2), actor="system") is None
    )


def test_a_gate_wait_is_never_moved_by_an_agent_read() -> None:
    case = _case("waiting_decision")
    gate_move = CtemCaseEvent(
        case_id=case.id,
        actor="system",
        kind="state",
        at=_T0,
        to_value="waiting_decision",
        reason="waits on x at gate ctem.mobilize",
    )
    request = CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="evidence_request",
        at=_T0 + timedelta(minutes=1),
        from_value=evidence_requests.evidence_reader_value("agent", _AGENT),
        to_value="open",
        reason=_READ,
    )
    assert evidence_waits._evidence_move(case, [gate_move, request], _T0 + timedelta(hours=1), actor="system") is None
    assert case.state == "waiting_decision"


def test_an_agent_read_still_holds_the_close_at_scoping() -> None:
    db, case = _Db(), _case("analyzing")
    evidence_waits.record_evidence_request(_session(db), case, _agent_request(), actor="agent", now=_T0, history=[])
    pending = evidence_requests.open_evidence_requests(db.rows)
    assert order.evidence_pending_refusal(open_gates.SCOPING_GATE, case.state, pending)


@pytest.mark.parametrize(
    ("extra", "message"),
    [({"reader": "robot"}, "reader"), ({"next_try_at": "tomorrow"}, "next_try_at")],
)
def test_a_bad_reader_or_next_try_is_refused(extra: dict[str, Any], message: str) -> None:
    with pytest.raises(CaseRuleError, match=message):
        evidence_waits.record_evidence_request(
            _session(_Db()), _case(), _agent_request(**extra), actor="agent", now=_T0
        )


def test_the_reader_value_round_trips_and_a_legacy_request_is_a_person() -> None:
    assert evidence_requests.evidence_reader(None) == {"reader": "person", "agent": None, "next_try_at": None}
    assert evidence_requests.evidence_reader_value("person", _AGENT) is None
    assert evidence_requests.evidence_reader(evidence_requests.evidence_reader_value("agent")) == {
        "reader": "agent",
        "agent": None,
        "next_try_at": None,
    }
    assert evidence_requests.evidence_reader(evidence_requests.evidence_reader_value("agent", "A|B")) == {
        "reader": "agent",
        "agent": "A B",
        "next_try_at": None,
    }
