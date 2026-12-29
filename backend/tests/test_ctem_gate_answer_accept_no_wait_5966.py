# SPDX-License-Identifier: Apache-2.0

"""#5966 (reopened): an accept card answered with no ``waited`` gate event is repaired and recorded.

``apply_answer`` wrote the ``answered`` gate event only when it paired a ``waited`` one, so an accept card filed
without a wait moved the case to ``accepted_risk`` with no answered gate event; the #5939 reason repair
returned at ``if not answers`` and never read the card. Now the repair reads every accepted case, anchors on the
answered decision of the accept gate when the history holds no answer, and ``apply_answer`` records the answered
gate event on every accept a person applies. The repair version is bumped so it runs again.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as ctem_cases_store
from app.services.ctem.cases import open_gates
from app.services.ctem.decisions import gate_answer as answer

NOW = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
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

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def all(self) -> Any:
        return self._value

    def __iter__(self) -> Any:
        return iter(self._value)


class _RepairDb:
    """An accepted case with no gate event at all; its accept decision answered, the card in ``Decision.ask``."""

    def __init__(self, case: CtemCase, *, answer_row: tuple[Any, Any] | None) -> None:
        self.case, self.answer_row = case, answer_row
        self.reads = 0
        self.added: list[Any] = []
        self.statements: list[str] = []

    async def execute(self, stmt: Any) -> _Result:
        self.reads += 1
        sql = str(stmt)
        self.statements.append(sql)
        if self.reads == 1:
            return _Result([self.case.id, self.case.id])
        if self.reads == 2:
            return _Result([self.case])
        if self.reads == 3:
            return _Result([])
        if "decisions.answered_by" in sql:
            return _Result([self.answer_row] if self.answer_row else [])
        if "decisions" in sql:
            return _Result([(ASK, None)])
        return _Result([])

    def add(self, row: Any) -> None:
        self.added.append(row)


class _Session:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.added: list[Any] = []

    async def execute(self, _stmt: Any) -> _Result:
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
        owner = kw["owner_user_id"] if kw["owner_user_id"] is not None else case.owner_user_id
        rules.check_transition(
            current=case.state,
            target=kw["state"],
            actor_kind=kw["actor_kind"],
            owner_user_id=owner if owner is not None else case.owner_group_id,
            reason=kw["reason"],
            accepted_until=kw["accepted_until"],
            now=kw["now"],
        )
        calls.append(kw)
        case.state = kw["state"]
        case.owner_user_id = owner
        case.accepted_reason = kw["reason"]
        case.accepted_until = kw["accepted_until"]
        return case

    monkeypatch.setattr(ctem_cases_store, "update_case", _update_case)
    return calls


def _accepted_case(reason: str = ACCEPT["effect"]) -> CtemCase:
    case = CtemCase(id=uuid.uuid4(), title="Accept the exposure of portal", state="accepted_risk")
    case.accepted_reason = reason
    return case


def _notes(added: list[Any]) -> list[Any]:
    return [r for r in added if isinstance(r, CtemCaseEvent) and r.kind == "note"]


@pytest.mark.asyncio
async def test_the_repair_corrects_an_accept_answered_with_no_waited_event() -> None:
    case = _accepted_case()
    db = _RepairDb(case, answer_row=({"option": ACCEPT["key"]}, uuid.UUID(PERSON)))
    totals = await answer.repair(cast(Any, db), now=NOW)
    assert totals["accepted_reasons_corrected"] == 1
    assert totals["cases_read"] == 1
    assert case.accepted_reason == PROPOSED
    [note] = _notes(db.added)
    assert PROPOSED in (note.reason or "")
    # The accepted cases are read with the waited ones, in one statement.
    assert "UNION" in db.statements[0] and "ctem_cases.state" in db.statements[0]
    # Idempotent: a second run finds the proposed reason and writes nothing.
    again = _RepairDb(case, answer_row=({"option": ACCEPT["key"]}, uuid.UUID(PERSON)))
    assert (await answer.repair(cast(Any, again), now=NOW))["accepted_reasons_corrected"] == 0
    assert _notes(again.added) == []


@pytest.mark.asyncio
async def test_a_reason_a_person_set_is_never_overwritten() -> None:
    case = _accepted_case("It is just a framework, we accept.")
    db = _RepairDb(case, answer_row=({"option": ACCEPT["key"]}, uuid.UUID(PERSON)))
    assert (await answer.repair(cast(Any, db), now=NOW))["accepted_reasons_corrected"] == 0
    assert case.accepted_reason == "It is just a framework, we accept." and _notes(db.added) == []


@pytest.mark.asyncio
async def test_no_answered_decision_or_no_person_corrects_nothing() -> None:
    case = _accepted_case()
    db = _RepairDb(case, answer_row=None)
    assert (await answer.repair(cast(Any, db), now=NOW))["accepted_reasons_corrected"] == 0
    assert case.accepted_reason == ACCEPT["effect"]
    agent = _RepairDb(case, answer_row=({"option": ACCEPT["key"]}, None))
    assert (await answer.repair(cast(Any, agent), now=NOW))["accepted_reasons_corrected"] == 0
    assert case.accepted_reason == ACCEPT["effect"] and _notes(agent.added) == []


@pytest.mark.asyncio
async def test_an_open_case_with_no_gate_event_is_not_read() -> None:
    case = CtemCase(id=uuid.uuid4(), title="Open case", state="analyzing")
    db = _RepairDb(case, answer_row=({"option": ACCEPT["key"]}, uuid.UUID(PERSON)))
    totals = await answer.repair(cast(Any, db), now=NOW)
    assert totals["cases_read"] == 0 and db.added == []


@pytest.mark.asyncio
async def test_an_accept_with_no_waited_event_records_the_answered_gate(writes: list[dict[str, Any]]) -> None:
    case = CtemCase(id=uuid.uuid4(), title="Accept the exposure of portal", state="waiting_decision")
    db = _Session(case, [])
    item = SimpleNamespace(correlation_key=f"ctem:accept-risk:{case.id}", status="open", result=None)
    reason, until = answer.option_acceptance(GATE, ACCEPT, text=None, accepted_until=None, now=NOW)
    assert await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option=ACCEPT["key"],
        label=ACCEPT["label"],
        by=PERSON,
        now=NOW,
        reason=reason or PROPOSED,
        accepted_until=until or NOW + timedelta(days=90),
        from_card=True,
    )
    assert case.state == "accepted_risk"
    gates = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.from_value, g.to_value, g.reason, g.evidence) for g in gates] == [
        (GATE, "answered", PERSON, ACCEPT["key"])
    ]


@pytest.mark.asyncio
async def test_a_refusal_with_no_waited_event_records_no_gate(writes: list[dict[str, Any]]) -> None:
    case = CtemCase(id=uuid.uuid4(), title="Accept the exposure of portal", state="waiting_decision")
    db = _Session(case, [])
    item = SimpleNamespace(correlation_key=f"ctem:accept-risk:{case.id}", status="open", result=None)
    await answer.apply_answer(cast(AsyncSession, db), item, option="decline", label="Do not accept", by=PERSON, now=NOW)
    assert [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"] == []


def test_the_repair_version_is_bumped_past_5966() -> None:
    assert int(answer.UPGRADE_REPAIR_VERSION) > 5966
    assert answer.UPGRADE_MARKER_KEY.endswith(f":{answer.UPGRADE_REPAIR_VERSION}")
