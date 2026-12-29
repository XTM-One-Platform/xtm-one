# SPDX-License-Identifier: Apache-2.0

"""#5966: the #5939 boot repair reads the asked card from the ``decisions`` row, never only from the item.

``answer_work_item`` clears ``WorkItem.ask`` when the card is answered, so for every card answered before #5939
shipped (the population the repair targets) the item's ask is ``None``: the repair found no card, corrected
nothing and marked itself done. The ask now comes from ``Decision.ask`` (written when the gate opens, never
cleared), the item's own ask only when no decision row holds one; the repair version is bumped so it runs again.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as ctem_cases_store
from app.services.ctem.cases import open_gates
from app.services.ctem.decisions import gate_answer as answer

NOW = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = answer.ACCEPT_RISK_GATE
PROPOSED = "The portal is internal only and a WAF rule blocks the exploit path."
ACCEPT = {
    "key": "accept_90d",
    "label": "Accept the risk with a review in 90 days",
    "effect": "The case moves to Accepted risk in your name with the reason above and a review date in 90 days.",
}
ASK = {"question": "Accept the exposure of portal?", "context": PROPOSED, "options": [ACCEPT]}


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._value

    def __iter__(self) -> Any:
        return iter(self._value)


class _RepairDb:
    """The answered item's ask cleared (``None``), its decision row holding the ask: as the database is today."""

    def __init__(self, case: CtemCase, events: list[Any], *, decision_ask: dict[str, Any] | None) -> None:
        self.case, self.events, self.decision_ask = case, events, decision_ask
        self.reads = 0
        self.added: list[Any] = []
        self.statements: list[str] = []

    async def execute(self, stmt: Any) -> _Result:
        self.reads += 1
        sql = str(stmt)
        self.statements.append(sql)
        if self.reads == 1:
            return _Result([self.case.id])
        if self.reads == 2:
            return _Result([self.case])
        if self.reads == 3:
            return _Result(self.events)
        if "decisions" in sql:
            return _Result([(self.decision_ask, None)])
        return _Result([])

    def add(self, row: Any) -> None:
        self.added.append(row)


class _Session:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.added: list[Any] = []
        self.statements: list[str] = []

    async def execute(self, stmt: Any) -> _Result:
        self.statements.append(str(stmt))
        return _Result(self.answers.pop(0) if self.answers else [])

    def add(self, row: Any) -> None:
        self.added.append(row)


@pytest.fixture(autouse=True)
def _no_open_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, _case_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _none)


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _update_case(db: Any, case: CtemCase, **kw: Any) -> CtemCase:
        rules.check_transition(
            current=case.state,
            target=kw["state"],
            actor_kind=kw["actor_kind"],
            owner_user_id=kw["owner_user_id"] if kw["owner_user_id"] is not None else case.owner_user_id,
            reason=kw["reason"],
            accepted_until=kw["accepted_until"],
            now=kw["now"],
        )
        calls.append(kw)
        case.state = kw["state"]
        case.accepted_reason = kw["reason"]
        case.accepted_until = kw["accepted_until"]
        return case

    monkeypatch.setattr(ctem_cases_store, "update_case", _update_case)
    return calls


def _gate(case: CtemCase, outcome: str, at: datetime, *, option: str | None = None) -> Any:
    return CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="gate",
        at=at,
        from_value=GATE,
        to_value=outcome,
        reason=PERSON,
        evidence=option,
    )


def _accepted_case() -> tuple[CtemCase, list[Any]]:
    case = CtemCase(id=uuid.uuid4(), title="Accept the exposure of portal", state="accepted_risk")
    case.accepted_reason = ACCEPT["effect"]
    events = [
        _gate(case, "waited", NOW - timedelta(days=3)),
        _gate(case, "answered", NOW - timedelta(days=2), option=ACCEPT["key"]),
    ]
    return case, events


def _notes(added: list[Any]) -> list[Any]:
    return [r for r in added if isinstance(r, CtemCaseEvent) and r.kind == "note"]


@pytest.mark.asyncio
async def test_the_repair_corrects_a_reason_whose_item_ask_was_cleared_at_answer() -> None:
    case, events = _accepted_case()
    db = _RepairDb(case, events, decision_ask=ASK)
    totals = await answer.repair(cast(Any, db), now=NOW)
    assert totals["accepted_reasons_corrected"] == 1
    assert case.accepted_reason == PROPOSED
    [note] = _notes(db.added)
    assert PROPOSED in (note.reason or "")
    assert any("decisions" in sql for sql in db.statements)
    # Idempotent: a second run finds the proposed reason and writes nothing.
    again = _RepairDb(case, events, decision_ask=ASK)
    assert (await answer.repair(cast(Any, again), now=NOW))["accepted_reasons_corrected"] == 0
    assert _notes(again.added) == []


@pytest.mark.asyncio
async def test_the_item_ask_is_the_fallback_when_no_decision_row_holds_one() -> None:
    case, events = _accepted_case()
    db = _Session([(None, ASK)])
    assert await answer._correct_accepted_reason(cast(AsyncSession, db), case, events, now=NOW)
    assert case.accepted_reason == PROPOSED
    # Neither the decision row nor the item holds an ask: nothing to correct.
    case, events = _accepted_case()
    empty = _Session([(None, None), ({}, None)])
    assert not await answer._correct_accepted_reason(cast(AsyncSession, empty), case, events, now=NOW)
    assert case.accepted_reason == ACCEPT["effect"] and empty.added == []


@pytest.mark.asyncio
async def test_the_decision_ask_wins_over_the_items() -> None:
    case, events = _accepted_case()
    stale = {"question": "Old card?", "context": "An older context.", "options": [ACCEPT]}
    db = _Session([(ASK, stale)])
    assert await answer._correct_accepted_reason(cast(AsyncSession, db), case, events, now=NOW)
    assert case.accepted_reason == PROPOSED


@pytest.mark.asyncio
async def test_a_missed_accept_reads_the_proposed_reason_from_the_decision_row(writes: list[dict[str, Any]]) -> None:
    case = CtemCase(id=uuid.uuid4(), title="Accept the exposure of portal", state="analyzing")
    answered_at = NOW - timedelta(days=2)
    events = [
        _gate(case, "waited", NOW - timedelta(days=3)),
        _gate(case, "answered", answered_at, option=ACCEPT["key"]),
    ]
    payload = {"answer": {"option": ACCEPT["key"], "label": ACCEPT["label"], "answered_at": answered_at.isoformat()}}
    db = _Session([], [payload], [(ASK, None)])
    assert await answer._apply_missed_accept(cast(AsyncSession, db), case, events, now=NOW)
    assert case.state == "accepted_risk" and case.accepted_reason == PROPOSED
    assert writes[0]["reason"] == PROPOSED
    assert "decisions" in db.statements[-1]


def test_the_repair_version_is_bumped_for_5966() -> None:
    assert int(answer.UPGRADE_REPAIR_VERSION) >= 5966
    assert answer.UPGRADE_MARKER_KEY.startswith("ctem:gate-answer-repair:")
    assert answer.UPGRADE_MARKER_KEY.endswith(f":{answer.UPGRADE_REPAIR_VERSION}")
