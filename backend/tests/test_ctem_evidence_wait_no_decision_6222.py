# SPDX-License-Identifier: Apache-2.0

"""#6222: a case never waits for a decision nobody was asked.

A person-reader evidence request parked its case in ``waiting_decision`` at the write, with no
``ctem:evidence:<case>`` item ever filed: the case counted as waiting for a decision and nobody
was asked. The case sweep now parks a case only while an open decision item of the case asks the
person, and sends a case parked on its requests with no open decision item back to ``analyzing``
once the writer's grace (``EVIDENCE_ITEM_GRACE``) is past. Cases parked before the fix are repaired
by the same sweep after the upgrade.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_status as status
from app.services.ctem.cases import evidence_waits

_T0 = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
_WHAT = "Confirm the agent version on build-01 at its source"


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _SweepDb:
    """Answers the sweep's reads in order: the cases, the evidence items, the open decision keys, the events."""

    def __init__(self, cases: list[CtemCase], events: list[Any], decisions: list[str] | None = None) -> None:
        self._answers: list[list[Any]] = [cases, [], list(decisions or []), *[events for _ in cases]]
        self.rows: list[Any] = []

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(self._answers.pop(0))

    def add(self, row: Any) -> None:
        self.rows.append(row)


def _case(state: str) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(), state=state, state_since=_T0, title="agent", remediation_kind="upgrade", demo=False
    )


def _event(case: CtemCase, kind: str, to: str, at: datetime, reason: str, frm: str | None = None) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="system", kind=kind, at=at, from_value=frm, to_value=to, reason=reason)


def _parked_history(case: CtemCase) -> list[CtemCaseEvent]:
    """The same-instant history of the report: request and park at T0, no item filed."""
    return [
        _event(case, "evidence_request", "open", _T0, _WHAT),
        _event(case, "state", "waiting_decision", _T0, f"{status.EVIDENCE_WAIT_LEAD}{_WHAT}", "analyzing"),
    ]


def _session(db: _SweepDb) -> AsyncSession:
    return cast(AsyncSession, db)


def _key(case: CtemCase) -> str:
    return f"{evidence_waits.EVIDENCE_ITEM_PREFIX}{case.id}"


@pytest.mark.asyncio
async def test_a_case_parked_with_no_decision_item_goes_back_to_analysis_past_the_grace() -> None:
    """Regression replay of the reported history: the sweep after the upgrade repairs the case."""
    case = _case("waiting_decision")
    db = _SweepDb([case], _parked_history(case))
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(hours=1)) == 1
    assert case.state == "analyzing"
    moves = [r for r in db.rows if r.kind == "state"]
    assert [(m.from_value, m.to_value, m.reason) for m in moves] == [
        ("waiting_decision", "analyzing", status.NO_DECISION_ITEM_REASON)
    ]


@pytest.mark.asyncio
async def test_the_repair_is_idempotent_and_never_parks_the_case_again() -> None:
    case = _case("waiting_decision")
    history = _parked_history(case)
    db = _SweepDb([case], history)
    await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(hours=1))
    again = _SweepDb([case], [*history, *db.rows])
    assert await evidence_waits.sweep_evidence_waits(_session(again), now=_T0 + timedelta(hours=2)) == 0
    assert case.state == "analyzing" and again.rows == []


@pytest.mark.asyncio
async def test_inside_the_grace_the_writer_still_has_time_to_file_the_item() -> None:
    case = _case("waiting_decision")
    db = _SweepDb([case], _parked_history(case))
    assert (
        await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + evidence_waits.EVIDENCE_ITEM_GRACE / 2) == 0
    )
    assert case.state == "waiting_decision" and db.rows == []


@pytest.mark.asyncio
async def test_an_open_evidence_item_keeps_the_case_waiting() -> None:
    case = _case("waiting_decision")
    db = _SweepDb([case], _parked_history(case), decisions=[_key(case)])
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(days=2)) == 0
    assert case.state == "waiting_decision"


@pytest.mark.asyncio
async def test_another_open_decision_of_the_case_also_counts() -> None:
    case = _case("waiting_decision")
    db = _SweepDb([case], _parked_history(case), decisions=[f"ctem:review:{case.id}"])
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(days=2)) == 0
    assert case.state == "waiting_decision"


@pytest.mark.asyncio
async def test_a_decision_of_another_case_does_not_count() -> None:
    case = _case("waiting_decision")
    db = _SweepDb([case], _parked_history(case), decisions=[f"{evidence_waits.EVIDENCE_ITEM_PREFIX}{uuid.uuid4()}"])
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(hours=1)) == 1
    assert case.state == "analyzing"


@pytest.mark.asyncio
async def test_a_case_in_analysis_is_parked_once_its_evidence_item_is_open() -> None:
    case = _case("analyzing")
    db = _SweepDb([case], _parked_history(case)[:1], decisions=[_key(case)])
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(hours=1)) == 1
    assert case.state == "waiting_decision"


def test_the_status_rule_parks_only_a_routed_request() -> None:
    case = _case("analyzing")
    assert status.after_evidence_request(case, _T0, pending=[_WHAT], parked=False, actor="system", routed=False) is None
    assert case.state == "analyzing"
    moved = status.after_evidence_request(case, _T0, pending=[_WHAT], parked=False, actor="system")
    assert moved is not None and case.state == "waiting_decision"


def test_the_routed_check_reads_the_newest_evidence_park() -> None:
    case = _case("waiting_decision")
    events = _parked_history(case)
    assert evidence_waits.evidence_routed(case, events, has_decision=False, now=_T0 + timedelta(minutes=5))
    assert not evidence_waits.evidence_routed(case, events, has_decision=False, now=_T0 + timedelta(minutes=30))
    assert evidence_waits.evidence_routed(case, events, has_decision=True, now=_T0 + timedelta(days=9))
    assert not evidence_waits.evidence_routed(_case("analyzing"), events, has_decision=False, now=_T0)
