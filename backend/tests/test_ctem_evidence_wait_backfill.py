# SPDX-License-Identifier: Apache-2.0

"""The upgrade move of the CTEM cases parked on evidence requests (#3887): the pure rules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.services.ctem.cases import case_status as status
from app.services.ctem.repairs import evidence_wait_backfill as backfill

_T0 = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
_NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


def _request(what: str, to: str, at: datetime) -> SimpleNamespace:
    return SimpleNamespace(kind="evidence_request", to_value=to, reason=what, at=at)


def _state(to: str, reason: str, at: datetime) -> SimpleNamespace:
    return SimpleNamespace(kind="state", to_value=to, reason=reason, at=at)


def test_an_open_request_in_analysis_parks_the_case_at_its_oldest_open_request() -> None:
    case_id = uuid.uuid4()
    events = [
        _request("Confirm tar on build-01", "open", _T0 + timedelta(hours=2)),
        _request("Confirm tar version", "open", _T0),
    ]
    move = backfill.plan(case_id, "analyzing", events, _NOW)
    assert move is not None
    assert (move.from_state, move.to_state, move.at) == ("analyzing", "waiting_decision", _T0)
    assert move.reason == f"{status.EVIDENCE_WAIT_LEAD}Confirm tar version (and 1 more)"


def test_an_answered_request_does_not_date_the_wait() -> None:
    events = [
        _request("first", "open", _T0),
        _request("first", "answered", _T0 + timedelta(hours=1)),
        _request("second", "open", _T0 + timedelta(hours=3)),
    ]
    move = backfill.plan(uuid.uuid4(), "new", events, _NOW)
    assert move is not None and move.at == _T0 + timedelta(hours=3)
    assert move.reason == f"{status.EVIDENCE_WAIT_LEAD}second"


def test_a_parked_case_with_every_request_answered_resumes_analysis() -> None:
    events = [
        _request("x", "open", _T0),
        _state("waiting_decision", f"{status.EVIDENCE_WAIT_LEAD}x", _T0),
        _request("x", "answered", _T0 + timedelta(hours=5)),
    ]
    move = backfill.plan(uuid.uuid4(), "waiting_decision", events, _NOW)
    assert move is not None
    assert (move.to_state, move.at) == ("analyzing", _T0 + timedelta(hours=5))


def test_a_case_waiting_on_a_gate_is_never_moved() -> None:
    events = [
        _request("x", "answered", _T0 + timedelta(hours=1)),
        _state("waiting_decision", "waits on owner at gate ctem.remediation.decision", _T0 + timedelta(hours=2)),
    ]
    assert backfill.plan(uuid.uuid4(), "waiting_decision", events, _NOW) is None
    # A gate wait with a request still open stays on the gate too.
    assert backfill.plan(uuid.uuid4(), "waiting_decision", [*events, _request("y", "open", _NOW)], _NOW) is None


def test_a_case_past_scoping_or_closed_is_never_moved() -> None:
    events = [_request("x", "open", _T0)]
    for state in ("remediating", "validating", "resolved", "accepted_risk", "mitigated_watching"):
        assert backfill.plan(uuid.uuid4(), state, events, _NOW) is None


def test_a_case_already_parked_with_a_request_open_is_left_as_it_is() -> None:
    events = [_request("x", "open", _T0), _state("waiting_decision", f"{status.EVIDENCE_WAIT_LEAD}x", _T0)]
    assert backfill.plan(uuid.uuid4(), "waiting_decision", events, _NOW) is None
