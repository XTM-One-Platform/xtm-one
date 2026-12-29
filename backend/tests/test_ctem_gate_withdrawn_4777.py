# SPDX-License-Identifier: Apache-2.0

"""#4777: a gate decision withdrawn (cancelled) is never recorded as "answered".

A close ends every gate still waiting with the ``cancelled`` outcome (evidence
``closed_with_case``), a decision item cancelled outside a close ends its gate the
same way (evidence ``decision_withdrawn``), the read models count such an end as no
answer (no person, no latency), and the boot repair relabels the closing answers
written before the fix.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services import ctem_case_audit as audit
from app.services import ctem_case_gate_records as gate_records
from app.services import ctem_case_status as case_status
from app.services import ctem_gate_answer as answer
from app.services.ctem.cases import gate_answers, open_gates, threat_package

NOW = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = "ctem.remediation.decision"


def _case(state: str = "waiting_decision") -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Close the exposure of portal", state=state, state_since=NOW)


def _gate(case: CtemCase, outcome: str, at: datetime, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor="agent", kind="gate", at=at, from_value=GATE, to_value=outcome, reason=PERSON, **kw
    )


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._value

    def __iter__(self) -> Any:
        return iter(self._value)


class _Session:
    """Answers the case read first, then the gate events; records every row added."""

    def __init__(self, case: CtemCase, events: list[CtemCaseEvent]) -> None:
        self.case = case
        self.events = events
        self.added: list[Any] = []
        self._reads = 0

    async def execute(self, _stmt: Any) -> _Result:
        self._reads += 1
        if self._reads == 1:
            return _Result(self.case)
        return _Result([e for e in self.events if e.kind == "gate"])

    def add(self, row: Any) -> None:
        self.added.append(row)
        if isinstance(row, CtemCaseEvent):
            self.events.append(row)


def _item(case: CtemCase) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), correlation_key=f"ctem:remediation:{case.id}")


@pytest.fixture
def no_other_item(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, _case_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _none)


def test_the_withdrawn_outcome_is_a_gate_outcome_that_moves_nothing() -> None:
    assert gate_answers.WITHDRAWN in threat_package.GATE_OUTCOMES
    case = _case("waiting_decision")
    moved = case_status.after_gate(case, NOW, key=GATE, outcome=gate_answers.WITHDRAWN, by="the platform", actor="system")
    assert moved is None and case.state == "waiting_decision"


@pytest.mark.asyncio
async def test_a_withdrawn_decision_ends_its_wait_without_an_answer(no_other_item: None) -> None:
    case = _case()
    events = [_gate(case, "waited", NOW - timedelta(days=1))]
    db: Any = _Session(case, events)
    assert await answer.pair_withdrawn(db, _item(case), now=NOW) is True
    written = db.added[0]
    assert (written.from_value, written.to_value, written.evidence) == (
        GATE,
        gate_answers.WITHDRAWN,
        answer.DECISION_WITHDRAWN,
    )
    assert written.to_value != "answered"
    # The close that follows writes nothing more: the wait already ended.
    assert gate_answers.unpaired_gates(events) == []


@pytest.mark.asyncio
async def test_a_gate_asked_again_keeps_waiting_on_its_open_item(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case()

    async def _open(_db: Any, case_id: str) -> set[str]:
        return {f"ctem:remediation:{case_id}:2"}

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _open)
    monkeypatch.setattr(
        open_gates, "waited_item_keys", lambda _g, cid: [f"ctem:remediation:{cid}", f"ctem:remediation:{cid}:2"]
    )
    db: Any = _Session(case, [_gate(case, "waited", NOW - timedelta(days=1))])
    assert await answer.pair_withdrawn(db, _item(case), now=NOW) is False
    assert db.added == []


@pytest.mark.asyncio
async def test_an_item_that_is_no_gate_writes_nothing() -> None:
    db: Any = _Session(_case(), [])
    assert await answer.pair_withdrawn(db, SimpleNamespace(correlation_key="dev:xtm-one-4777"), now=NOW) is False
    assert db.added == []


def test_the_read_models_count_a_withdrawal_as_no_answer() -> None:
    case = _case("resolved")
    waited = _gate(case, "waited", NOW - timedelta(days=2))
    ended = gate_answers.closing_answer(case, waited, NOW)
    served = [
        {"at": e.at.isoformat(), "actor": e.actor, "kind": e.kind, "from": e.from_value, "to": e.to_value}
        for e in (waited, ended)
    ]
    annotated = audit.annotate(served)
    asked = next(e for e in annotated if e.get("to") == "waited")
    # Paired, so the case waits on nobody, but never a person's answer.
    assert asked["answer"]["outcome"] == gate_answers.WITHDRAWN
    assert audit.open_wait(served) is None or audit.open_wait(served).get("gate") is None  # type: ignore[union-attr]
    assert next(e for e in annotated if e.get("to") == gate_answers.WITHDRAWN)["autonomy"] == audit.SYSTEM
    assert gate_records._EVENT_STATUS[gate_answers.WITHDRAWN] == gate_records.CANCELLED


@pytest.mark.asyncio
async def test_the_repair_relabels_the_closing_answers_written_before_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case("resolved")
    old_close = _gate(case, "answered", NOW - timedelta(hours=1), evidence=gate_answers.CLOSED_WITH_CASE)
    old_close.reason = "the platform"
    old_close.actor = "system"
    a_person = _gate(case, "answered", NOW - timedelta(hours=3), evidence="approve")
    events = [
        _gate(case, "waited", NOW - timedelta(hours=4)),
        a_person,
        _gate(case, "waited", NOW - timedelta(hours=2)),
    ]
    events.append(old_close)

    class _RepairDb:
        def __init__(self) -> None:
            self.reads = 0
            self.added: list[Any] = []

        async def execute(self, _stmt: Any) -> _Result:
            self.reads += 1
            if self.reads == 1:
                return _Result([case.id])
            if self.reads == 2:
                return _Result([case])
            return _Result(events)

        def add(self, row: Any) -> None:
            self.added.append(row)

    db: Any = _RepairDb()
    totals = await answer.repair(db, now=NOW)
    assert totals["closing_answers_relabelled"] == 1
    assert old_close.to_value == gate_answers.WITHDRAWN
    # A person's answer is left as it is.
    assert a_person.to_value == "answered"
