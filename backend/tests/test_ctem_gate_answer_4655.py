# SPDX-License-Identifier: Apache-2.0

"""#4655: a gate's answer pairs its wait on the case and moves the case out of waiting_decision.

Before #4655 ``waiting_on`` kept a gate whose decision was answered (only the history was read)
and a case answered "run the check" stayed ``waiting_decision`` with nothing pending.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import gate_answers, open_gates
from app.services.ctem.decisions import gate_answer as answer

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._value


class _Session:
    """Answers the case read, then the events read; records every row added."""

    def __init__(self, case: CtemCase, events: list[CtemCaseEvent]) -> None:
        self.case = case
        self.events = events
        self.added: list[Any] = []
        self._reads = 0

    async def execute(self, _stmt: Any) -> _Result:
        self._reads += 1
        return _Result(self.case if self._reads == 1 else list(self.events))

    def add(self, row: Any) -> None:
        self.added.append(row)
        if isinstance(row, CtemCaseEvent):
            self.events.append(row)


def FakeSession(case: CtemCase, events: list[CtemCaseEvent]) -> Any:  # noqa: N802
    """A session typed as the AsyncSession the code under test takes."""
    return _Session(case, events)


def _case(state: str = "waiting_decision") -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Close the exposure of portal", state=state)


def _gate(case: CtemCase, key: str, outcome: str, at: datetime, by: str = "") -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor="agent", kind="gate", at=at, from_value=key, to_value=outcome, reason=by or None
    )


def _served(events: list[CtemCaseEvent]) -> list[dict[str, Any]]:
    """The events as ``case_position`` serves them to ``open_wait`` (newest first)."""
    rows = [
        {
            "at": e.at.isoformat(),
            "actor": e.actor,
            "kind": e.kind,
            "issue": None,
            "from": e.from_value,
            "to": e.to_value,
            "reason": e.reason,
        }
        for e in events
    ]
    return sorted(rows, key=lambda r: r["at"], reverse=True)


@pytest.fixture
def no_open_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, _case_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _none)


def _item(gate_prefix: str, case: CtemCase) -> Any:
    return SimpleNamespace(correlation_key=f"{gate_prefix}{case.id}")


@pytest.mark.asyncio
async def test_an_answered_decision_is_no_longer_what_the_case_waits_on(no_open_keys: None) -> None:
    # Acceptance 1: remediation.decision waited; its item is answered (decline: starts nothing).
    case = _case()
    events = [_gate(case, "ctem.remediation.decision", "waited", NOW - timedelta(days=2), PERSON)]
    assert audit.open_wait(_served(events))["gate"] == "ctem.remediation.decision"  # type: ignore[index]
    db = FakeSession(case, events)
    wrote = await answer.apply_answer(db, _item("ctem:remediation:", case), option="decline", by=PERSON, now=NOW)
    assert wrote
    wait = audit.open_wait(_served(db.events))
    assert wait is None or wait.get("gate") != "ctem.remediation.decision"
    # Declining starts nothing: the run decides the next state (#1675).
    assert case.state == "waiting_decision"


@pytest.mark.asyncio
async def test_run_check_moves_the_case_to_validating_and_clears_waiting_on(no_open_keys: None) -> None:
    # Acceptance 2: validation answered run_check: validating while the check runs, waiting on nobody.
    case = _case()
    events = [
        _gate(case, "ctem.remediation.decision", "waited", NOW - timedelta(days=2), PERSON),
        _gate(case, "ctem.remediation.decision", "answered", NOW - timedelta(days=1), PERSON),
        _gate(case, "ctem.validation.non_readonly", "waited", NOW - timedelta(hours=1), PERSON),
    ]
    db = FakeSession(case, events)
    await answer.apply_answer(db, _item("ctem:validation:", case), option="run_check", by=PERSON, now=NOW)
    assert case.state == "validating"
    moves = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert moves and moves[-1].from_value == "waiting_decision" and moves[-1].to_value == "validating"
    # The served history now ends in validating with every wait paired: waiting_on is null.
    assert audit.open_wait([w for w in _served(db.events) if w["kind"] == "gate"]) is None


@pytest.mark.asyncio
async def test_a_newer_decision_parks_the_case_on_that_gate_again(no_open_keys: None) -> None:
    # Acceptance 3: after the answer, the loop files ctem.mobilize: waiting_decision on that gate.
    from app.services.ctem.cases import threat_package

    case = _case()
    events = [_gate(case, "ctem.validation.non_readonly", "waited", NOW - timedelta(hours=1), PERSON)]
    db = FakeSession(case, events)
    await answer.apply_answer(db, _item("ctem:validation:", case), option="run_check", by=PERSON, now=NOW)
    assert case.state == "validating"
    threat_package.record_gate(
        db, case, key="ctem.mobilize", outcome="waited", by=PERSON, now=NOW + timedelta(minutes=5)
    )
    assert case.state == "waiting_decision"
    assert audit.open_wait(_served(db.events))["gate"] == "ctem.mobilize"  # type: ignore[index]


@pytest.mark.asyncio
async def test_the_case_keeps_waiting_while_another_decision_or_evidence_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Acceptance 4, the converse: waiting_decision holds only on an open decision or evidence request.
    case = _case()
    events = [_gate(case, "ctem.validation.non_readonly", "waited", NOW - timedelta(hours=1), PERSON)]

    async def _other(_db: Any, case_id: str) -> set[str]:
        return {f"ctem:validation:{case_id}", f"ctem:accept-risk:{case_id}"}

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _other)
    await answer.apply_answer(
        FakeSession(case, events), _item("ctem:validation:", case), option="run_check", by=PERSON, now=NOW
    )
    assert case.state == "waiting_decision"

    async def _none(_db: Any, _case_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _none)
    case2 = _case()
    evidence = CtemCaseEvent(
        case_id=case2.id,
        actor="agent",
        kind="evidence_request",
        at=NOW - timedelta(hours=2),
        to_value="open",
        reason="the portal's running version",
    )
    events2 = [evidence, _gate(case2, "ctem.validation.non_readonly", "waited", NOW - timedelta(hours=1), PERSON)]
    await answer.apply_answer(
        FakeSession(case2, events2), _item("ctem:validation:", case2), option="run_check", by=PERSON, now=NOW
    )
    assert case2.state == "waiting_decision"
    # Nothing open: the same answer moves it on.
    case3 = _case()
    events3 = [_gate(case3, "ctem.validation.non_readonly", "waited", NOW - timedelta(hours=1), PERSON)]
    await answer.apply_answer(
        FakeSession(case3, events3), _item("ctem:validation:", case3), option="run_check", by=PERSON, now=NOW
    )
    assert case3.state == "validating"


@pytest.mark.asyncio
async def test_approve_on_a_gate_without_a_next_status_moves_nothing(no_open_keys: None) -> None:
    # #5445: a gate whose next step is none (GATE_NEXT None) never starts an analysis by code.
    case = _case()
    events = [_gate(case, "ctem.accept_risk", "waited", NOW - timedelta(hours=1), PERSON)]
    db = FakeSession(case, events)
    wrote = await answer.apply_answer(db, _item("ctem:accept-risk:", case), option="approve", by=PERSON, now=NOW)
    assert wrote and case.state == "waiting_decision"
    assert not [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]


@pytest.mark.asyncio
async def test_an_already_paired_wait_is_not_answered_twice(no_open_keys: None) -> None:
    case = _case("validating")
    events = [
        _gate(case, "ctem.validation.non_readonly", "waited", NOW - timedelta(hours=2), PERSON),
        _gate(case, "ctem.validation.non_readonly", "answered", NOW - timedelta(hours=1), PERSON),
    ]
    db = FakeSession(case, events)
    wrote = await answer.apply_answer(db, _item("ctem:validation:", case), option="run_check", by=PERSON, now=NOW)
    assert not wrote and db.added == []


def test_keys_and_options() -> None:
    cid = str(uuid.uuid4())
    assert gate_answers.gate_key(f"ctem:validation:{cid}") == ("ctem.validation.non_readonly", cid)
    assert gate_answers.gate_key(f"ctem:f1:launch:{cid}") == ("ctem.validation.non_readonly", cid)
    assert gate_answers.gate_key(f"ctem:f2:mobilize:{cid}") == ("ctem.mobilize", cid)
    assert gate_answers.gate_key("dev:xtm-one-4655") is None
    assert gate_answers.starts_work("run_check") and gate_answers.starts_work("approve")
    for nothing in ("", None, "decline", "do_not_run", "reject", "park", "later", "reject_and_close"):
        assert not gate_answers.starts_work(nothing)
