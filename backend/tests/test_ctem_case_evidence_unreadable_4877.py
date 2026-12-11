# SPDX-License-Identifier: Apache-2.0

"""A fact no connected source reads becomes a remediation option, never a person's evidence question (#4877).

The loop records such a request ``reader: none`` with the sources checked and the remediation proposed
(what to do and its readable proof): it never parks the case on a person, the case history says in plain
words that the fact is not readable and what is proposed, and an open ``ctem:evidence:<case>`` card that
asked a person to collect it is cancelled. A fact a fleet member reads (``reader: agent``, #4849, #4311)
and a fact only a person confirms (``reader`` absent) keep their routing.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services import ctem_case_loop as loop
from app.services import ctem_case_status as status
from app.services import ctem_gate_order as order
from app.services.ctem_cases import CaseRuleError

_T0 = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
_FACT = "version of the bundled binary under the package manager's tools folder"
_ASSETS = "laptop-042"
_SOURCES = "Defender advanced hunting (30 days), Defender vulnerability inventory"
_REMEDIATION = "upgrade the package manager to the release bundling the fixed binary; proof: EDR read of its version"


class _Db:
    def __init__(self, items: list[Any] | None = None) -> None:
        self.rows: list[Any] = []
        self.items = items or []

    def add(self, row: Any) -> None:
        self.rows.append(row)

    async def execute(self, _statement: Any) -> Any:
        items = [i for i in self.items if i.status not in ("done", "cancelled")]
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: items))


def _session(db: _Db) -> AsyncSession:
    return cast(AsyncSession, db)


def _case(state: str = "analyzing") -> CtemCase:
    return CtemCase(id=uuid.uuid4(), state=state, state_since=_T0, title="threat", remediation_kind="upgrade")


def _unreadable(**extra: Any) -> dict[str, Any]:
    return {
        "what": _FACT,
        "assets": _ASSETS,
        "reader": "none",
        "sources": _SOURCES,
        "remediation": _REMEDIATION,
        **extra,
    }


def _states(db: _Db) -> list[tuple[str | None, str | None]]:
    return [(r.from_value, r.to_value) for r in db.rows if r.kind == "state"]


def test_an_unreadable_fact_never_parks_the_case_on_a_person() -> None:
    db, case = _Db(), _case("analyzing")
    loop.record_evidence_request(_session(db), case, _unreadable(), actor="agent", now=_T0, history=[])
    assert case.state == "analyzing"
    assert _states(db) == []
    request = next(r for r in db.rows if r.kind == "evidence_request")
    read = order.evidence_reader(request.from_value)
    assert read["reader"] == "none"
    assert read["sources"] == _SOURCES
    assert read["remediation"] == _REMEDIATION[:170]
    assert len(request.from_value) <= 300
    assert order.person_evidence_requests(db.rows) == []
    assert loop._evidence_move(case, list(db.rows), _T0 + timedelta(hours=1), actor="system") is None


def test_the_case_history_says_the_fact_is_not_readable_with_sources_and_remediation() -> None:
    db, case = _Db(), _case("analyzing")
    loop.record_evidence_request(_session(db), case, _unreadable(), actor="agent", now=_T0, history=[])
    note = next(r for r in db.rows if r.kind == "note")
    assert "not readable by any connected source" in note.reason
    assert f"sources checked: {_SOURCES}" in note.reason
    assert "remediation proposed: upgrade the package manager" in note.reason


def test_an_unreadable_fact_needs_its_remediation() -> None:
    db, case = _Db(), _case("analyzing")
    with pytest.raises(CaseRuleError, match=r"ctem\.mobilize"):
        loop.record_evidence_request(
            _session(db), case, _unreadable(remediation=""), actor="agent", now=_T0, history=[]
        )
    assert db.rows == []


def test_a_case_parked_on_a_person_question_resumes_once_the_fact_is_recorded_unreadable() -> None:
    db, case = _Db(), _case("analyzing")
    loop.record_evidence_request(
        _session(db), case, {"what": _FACT, "assets": _ASSETS}, actor="agent", now=_T0, history=[]
    )
    assert case.state == "waiting_decision"
    later = _T0 + timedelta(minutes=5)
    loop.record_evidence_request(_session(db), case, _unreadable(), actor="agent", now=later, history=list(db.rows))
    assert case.state == "analyzing"
    reason = [r.reason for r in db.rows if r.kind == "state"][-1]
    assert reason == order.unreadable_reason({"what": _FACT, "sources": _SOURCES, "remediation": _REMEDIATION[:170]})


def test_a_person_request_beside_an_unreadable_fact_still_parks_on_the_person() -> None:
    db, case = _Db(), _case("analyzing")
    loop.record_evidence_request(_session(db), case, _unreadable(), actor="agent", now=_T0, history=[])
    loop.record_evidence_request(
        _session(db),
        case,
        {"what": "is the device used for payments", "assets": _ASSETS},
        actor="agent",
        now=_T0 + timedelta(minutes=1),
        history=list(db.rows),
    )
    assert case.state == "waiting_decision"
    assert order.person_evidence_requests(db.rows) == ["is the device used for payments"]
    assert order.unreadable_evidence(db.rows) is None


def test_an_agent_read_keeps_its_routing() -> None:
    # #4311 / #4849: a fact a fleet member reads goes to that member, never to the remediation route.
    db, case = _Db(), _case("analyzing")
    request = {"what": _FACT, "assets": _ASSETS, "reader": "agent", "agent": "Remediation Coordinator"}
    loop.record_evidence_request(_session(db), case, request, actor="agent", now=_T0, history=[])
    assert order.unreadable_evidence(db.rows) is None
    wait = order.agent_evidence_wait(db.rows)
    assert wait is not None
    assert wait["agent"] == "Remediation Coordinator"
    assert not [r for r in db.rows if r.kind == "note"]


def _item(case: CtemCase, item_status: str = "blocked") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"{loop.EVIDENCE_ITEM_PREFIX}{case.id}",
        status=item_status,
        needs_human=True,
        completed_at=None,
        last_activity_at=None,
        result=None,
    )


async def test_the_open_person_card_is_cancelled_once_only_unreadable_facts_remain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _case("waiting_decision")
    card = _item(case)
    db = _Db([card])
    cancelled: list[Any] = []

    async def _rows(_db: Any, item_id: Any, _reason: str) -> None:
        cancelled.append(item_id)

    monkeypatch.setattr("app.services.ctem_mobilize_premise._cancel_decision_rows", _rows)
    recorder = _Db()
    loop.record_evidence_request(_session(recorder), case, _unreadable(), actor="agent", now=_T0, history=[])
    count = await loop.cancel_unreadable_evidence_question(_session(db), case, recorder.rows, now=_T0)
    assert count == 1
    assert card.status == "cancelled"
    assert card.needs_human is False
    assert card.result == loop.UNREADABLE_QUESTION_RESULT
    assert cancelled == [card.id]


async def test_a_card_for_a_person_question_stays() -> None:
    case = _case("waiting_decision")
    card = _item(case)
    db = _Db([card])
    recorder = _Db()
    loop.record_evidence_request(
        _session(recorder), case, {"what": _FACT, "assets": _ASSETS}, actor="agent", now=_T0, history=[]
    )
    assert await loop.cancel_unreadable_evidence_question(_session(db), case, recorder.rows, now=_T0) == 0
    assert card.status == "blocked"


def test_the_wait_reason_of_an_unreadable_fact_names_no_person() -> None:
    reason = order.unreadable_reason({"what": _FACT, "sources": None, "remediation": None})
    assert "a person" not in reason
    assert status.EVIDENCE_WAIT_LEAD not in reason
