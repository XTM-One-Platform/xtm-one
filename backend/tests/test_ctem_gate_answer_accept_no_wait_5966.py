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
