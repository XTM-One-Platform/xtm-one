# SPDX-License-Identifier: Apache-2.0

"""#4677: a closed case waits on nobody.

``case_position`` serves ``waiting_on: None`` for a case in a closed state, whatever its
history holds; a close answers every gate still waiting (option ``closed_with_case``), and the
#4655 repair pairs the waits of the cases closed before the fix.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.models.ctem_case import CLOSED_STATES, CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import close_cancel, gate_answers
from app.services.ctem.decisions import gate_answer as answer
from app.services.ctem.reporting.cases_view import ViewerView, case_position

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = "ctem.remediation.decision"


def _case(state: str) -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Close the exposure of portal", state=state, state_since=NOW)


def _gate(case: CtemCase, key: str, outcome: str, at: datetime, by: str = "") -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor="agent", kind="gate", at=at, from_value=key, to_value=outcome, reason=by or None
    )


def _state(case: CtemCase, to: str, at: datetime) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="system", kind="state", at=at, from_value=None, to_value=to)


def _waited_then_closed(state: str) -> tuple[CtemCase, list[CtemCaseEvent]]:
    case = _case(state)
    events = [
        _gate(case, GATE, "waited", NOW - timedelta(days=10), PERSON),
        _gate(case, "ctem.mobilize", "passed_automatically", NOW - timedelta(days=2)),
        _state(case, state, NOW - timedelta(hours=1)),
    ]
    return case, events


@pytest.mark.parametrize("state", CLOSED_STATES)
def test_a_closed_case_waits_on_nobody(state: str) -> None:
    # Acceptance 1 and 2: an unpaired remediation wait, then resolved / accepted_risk / mitigated_watching.
    case, events = _waited_then_closed(state)
    position = case_position(events, ViewerView(), PERSON, state=case.state)
    assert position["waiting_on"] is None
    # The phase stays the last one the case worked in (issue fix 4: kept, documented).
    assert position["phase"] in audit.PHASES


def test_an_open_case_still_names_its_wait() -> None:
    case, events = _waited_then_closed("waiting_decision")
    position = case_position(events, ViewerView(), PERSON, state=case.state)
    assert position["waiting_on"] is not None and position["waiting_on"]["gate"] == GATE
    # Without a state (an old caller), the history alone answers, as before.
    assert case_position(events, ViewerView(), PERSON)["waiting_on"]["gate"] == GATE


def test_a_reopened_case_names_the_new_gate() -> None:
    # Acceptance 3: closed, reopened by a retest, then a new gate waits.
    case, events = _waited_then_closed("resolved")
    events += [
        _gate(case, GATE, "answered", NOW - timedelta(hours=1), "the platform"),
        _state(case, "validating", NOW - timedelta(minutes=30)),
        _gate(case, "ctem.validation.non_readonly", "waited", NOW - timedelta(minutes=10), PERSON),
    ]
    case.state = "waiting_decision"
    position = case_position(events, ViewerView(), PERSON, state=case.state)
    assert position["waiting_on"]["gate"] == "ctem.validation.non_readonly"


def test_unpaired_gates_names_each_gate_left_waiting() -> None:
    case = _case("resolved")
    events = [
        _gate(case, GATE, "waited", NOW - timedelta(days=3)),
        _gate(case, "ctem.validation.non_readonly", "waited", NOW - timedelta(days=2)),
        _gate(case, "ctem.validation.non_readonly", "answered", NOW - timedelta(days=1)),
        _gate(case, "ctem.mobilize", "passed_automatically", NOW - timedelta(days=1)),
    ]
    assert [e.from_value for e in gate_answers.unpaired_gates(events)] == [GATE]


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._value

    def __iter__(self) -> Any:
        return iter(self._value)


class _Db:
    """Serves the case's gate events to every read; records every row added."""

    def __init__(self, events: list[CtemCaseEvent]) -> None:
        self.events = events
        self.added: list[Any] = []

    async def execute(self, _stmt: Any) -> _Result:
        return _Result([e for e in self.events if e.kind == "gate"])

    def add(self, row: Any) -> None:
        self.added.append(row)
        if isinstance(row, CtemCaseEvent):
            self.events.append(row)


@pytest.mark.asyncio
async def test_the_close_answers_every_gate_still_waiting() -> None:
    case, events = _waited_then_closed("resolved")
    db: Any = _Db(events)
    assert await gate_answers.pair_waits_on_close(db, case, now=NOW) == 1
    written = db.added[0]
    # Nobody answered (#4777): the close ends the wait as withdrawn, never answered.
    assert (written.kind, written.from_value, written.to_value) == ("gate", GATE, gate_answers.WITHDRAWN)
    assert written.evidence == gate_answers.CLOSED_WITH_CASE
    # The history tells the story the read model serves, open state or not.
    served = [
        {"at": e.at.isoformat(), "actor": e.actor, "kind": e.kind, "from": e.from_value, "to": e.to_value}
        for e in db.events
    ]
    wait = audit.open_wait(served)
    assert wait is None or wait.get("gate") is None
    # Idempotent: a second close writes nothing.
    assert await gate_answers.pair_waits_on_close(db, case, now=NOW) == 0


@pytest.mark.asyncio
async def test_cancel_on_close_pairs_the_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_delete as ctem_case_delete

    async def _cancel(*_a: Any, **_k: Any) -> tuple[list[Any], list[Any]]:
        return [], []

    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    case, events = _waited_then_closed("resolved")
    db: Any = _Db(events)
    await close_cancel.cancel_on_close(db, case, state="resolved", actor=PERSON, actor_kind="user", now=NOW)
    assert [(e.from_value, e.evidence) for e in db.added] == [(GATE, gate_answers.CLOSED_WITH_CASE)]


@pytest.mark.asyncio
async def test_a_retired_asset_close_pairs_the_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    # Review of #4690: the retired-asset sweep and the drift close go through _cancel_decisions.
    from app.services.ctem.cases import case_asset_retire as retire
    from app.services.ctem.cases import case_delete as ctem_case_delete

    async def _cancel(*_a: Any, **_k: Any) -> tuple[list[Any], list[Any]]:
        return [], []

    async def _requests(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    monkeypatch.setattr(close_cancel, "answer_open_evidence_requests", _requests)
    case, events = _waited_then_closed("resolved")
    db: Any = _Db(events)
    await retire._cancel_decisions(db, case, evidence=retire.REMOVED, subject="host-1", now=NOW)
    assert [(e.from_value, e.evidence) for e in db.added] == [(GATE, gate_answers.CLOSED_WITH_CASE)]


@pytest.mark.asyncio
async def test_a_demo_case_is_left_as_it_is() -> None:
    case, events = _waited_then_closed("resolved")
    case.demo = True
    db: Any = _Db(events)
    assert await gate_answers.pair_waits_on_close(db, case, now=NOW) == 0


def test_the_repair_runs_again_for_closed_cases() -> None:
    # #4677 bumped it, #4879 and #5445 bumped it again: a boot whose marker predates
    # #4677 still runs the repair that ends the waits of closed cases.
    assert int(answer.UPGRADE_REPAIR_VERSION) >= 4677
    assert answer.UPGRADE_MARKER_KEY.endswith(f":{answer.UPGRADE_REPAIR_VERSION}")
