# SPDX-License-Identifier: Apache-2.0

"""A withdrawn evidence question never parks its case again (#4847).

The ``ctem:evidence:<case>`` item of a request was cancelled (an SLA breach replaced it with a
remediation decision) and no ``answered`` event was written: the evidence sweep read the request
as open and moved the case back to ``waiting_decision`` after every later answer. The sweep now
answers, as withdrawn, every request asked at or before an ended question item when the case
holds no open one, so the case stays in analysis and a case parked on it is repaired.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_status as status
from app.services.ctem.cases import evidence_requests, evidence_waits

_T0 = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
_WHAT = "Confirm tar is installed on build-01 at its source"


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _SweepDb:
    """Answers the sweep's reads in order: the cases, the evidence items, the open decision keys (#6222),
    then each case's events."""

    def __init__(
        self,
        cases: list[CtemCase],
        items: list[tuple[str, str, Any, datetime]],
        events: list[Any],
        decisions: list[str] | None = None,
    ) -> None:
        self._answers: list[list[Any]] = [cases, items, list(decisions or []), *[events for _ in cases]]
        self.rows: list[Any] = []

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(self._answers.pop(0))

    def add(self, row: Any) -> None:
        self.rows.append(row)


def _case(state: str) -> CtemCase:
    return CtemCase(id=uuid.uuid4(), state=state, state_since=_T0, title="tar", remediation_kind="upgrade", demo=False)


def _event(case: CtemCase, kind: str, to: str, at: datetime, reason: str, frm: str | None = None) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="system", kind=kind, at=at, from_value=frm, to_value=to, reason=reason)


def _history(case: CtemCase) -> list[CtemCaseEvent]:
    """The acceptance history: asked and parked at T0, question cancelled at T1, defer answered at T2."""
    return [
        _event(case, "evidence_request", "open", _T0, _WHAT),
        _event(case, "state", "waiting_decision", _T0, f"{status.EVIDENCE_WAIT_LEAD}{_WHAT}", "analyzing"),
        _event(case, "state", "analyzing", _T0 + timedelta(hours=2), "gate answered defer", "waiting_decision"),
    ]


def _item(case: CtemCase, item_status: str, filed: datetime) -> tuple[str, str, Any, datetime]:
    return (f"{evidence_waits.EVIDENCE_ITEM_PREFIX}{case.id}", item_status, {}, filed)


def _session(db: _SweepDb) -> AsyncSession:
    return cast(AsyncSession, db)


@pytest.mark.asyncio
async def test_a_cancelled_question_never_parks_its_case_again() -> None:
    case = _case("analyzing")
    db = _SweepDb([case], [_item(case, "cancelled", _T0 + timedelta(seconds=5))], _history(case))
    moved = await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(hours=3))
    assert moved == 0
    assert case.state == "analyzing"
    assert not [r for r in db.rows if r.kind == "state"]
    answers = [r for r in db.rows if r.kind == "evidence_request"]
    assert [(a.to_value, a.reason, a.evidence, a.actor) for a in answers] == [
        ("answered", _WHAT, evidence_waits.WITHDRAWN_EVIDENCE_REQUEST, "system")
    ]
    assert evidence_requests.open_evidence_requests([*_history(case), *answers]) == []


@pytest.mark.asyncio
async def test_a_case_parked_on_a_withdrawn_question_goes_back_to_analysis() -> None:
    """The repair of the cases already parked: same sweep, every pass, idempotent."""
    case = _case("waiting_decision")
    history = _history(case)[:2]
    db = _SweepDb([case], [_item(case, "cancelled", _T0 + timedelta(seconds=5))], history)
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(days=1)) == 1
    assert case.state == "analyzing"
    again = _SweepDb([case], [_item(case, "cancelled", _T0 + timedelta(seconds=5))], [*history, *db.rows])
    assert await evidence_waits.sweep_evidence_waits(_session(again), now=_T0 + timedelta(days=2)) == 0
    assert again.rows == []


@pytest.mark.asyncio
async def test_an_open_question_item_keeps_the_case_waiting() -> None:
    case = _case("analyzing")
    items = [_item(case, "cancelled", _T0 - timedelta(days=1)), _item(case, "blocked", _T0 + timedelta(seconds=5))]
    db = _SweepDb([case], items, _history(case)[:1], decisions=[f"{evidence_waits.EVIDENCE_ITEM_PREFIX}{case.id}"])
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(hours=1)) == 1
    assert case.state == "waiting_decision"
    assert not [r for r in db.rows if r.kind == "evidence_request"]


@pytest.mark.asyncio
async def test_a_request_with_no_question_item_ever_filed_never_parks() -> None:
    """#6222: a request no open decision item asks parks nothing; the case stays in analysis."""
    case = _case("analyzing")
    db = _SweepDb([case], [], _history(case)[:1])
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(hours=1)) == 0
    assert case.state == "analyzing"
    assert not db.rows


@pytest.mark.asyncio
async def test_a_request_asked_after_the_withdrawn_question_stays_open() -> None:
    case = _case("analyzing")
    later = "Confirm the version on build-02"
    history = [*_history(case), _event(case, "evidence_request", "open", _T0 + timedelta(hours=4), later)]
    decision = [f"{evidence_waits.EVIDENCE_ITEM_PREFIX}{case.id}"]
    db = _SweepDb([case], [_item(case, "cancelled", _T0 + timedelta(seconds=5))], history, decisions=decision)
    assert await evidence_waits.sweep_evidence_waits(_session(db), now=_T0 + timedelta(hours=5)) == 1
    answered = [r.reason for r in db.rows if r.kind == "evidence_request"]
    assert answered == [_WHAT]
    assert case.state == "waiting_decision"
    assert later in next(r.reason for r in db.rows if r.kind == "state")


def test_the_bound_keeps_a_request_asked_again_after_it() -> None:
    case = _case("analyzing")
    events = [
        _event(case, "evidence_request", "open", _T0, _WHAT),
        _event(case, "evidence_request", "open", _T0 + timedelta(hours=1), _WHAT.upper()),
    ]
    assert evidence_requests.open_evidence_requests_asked_by(events, _T0 + timedelta(minutes=5)) == []
    assert evidence_requests.open_evidence_requests_asked_by(events, None) == [_WHAT.upper()]
