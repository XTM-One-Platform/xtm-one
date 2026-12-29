# SPDX-License-Identifier: Apache-2.0

"""#5298: a person's accept answer on the dedicated ``ctem.accept_risk`` gate records the accepted risk.

Before, only the remediation decision's card accepted the risk (#5174): an accept answer on
``ctem.accept_risk`` (``accept_90d``, "Accept the risk with a review in 90 days") paired the wait
and moved nothing, and no agent may accept the risk. The answer now goes through the same path
(``apply_answer`` -> ``_accept_risk`` -> ``ctem_cases_store.update_case``), with the reason and the
review date the option carries (``option_acceptance``); a decline and an agent's answer move nothing.
"""

from __future__ import annotations

import re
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
from app.services.work_item import accepts_risk_option

NOW = datetime(2026, 12, 13, 14, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = "ctem.accept_risk"
ACCEPT_90D = {
    "key": "accept_90d",
    "label": "Accept the risk with a review in 90 days",
    "effect": "The case is closed as accepted risk and returns to New for review in 90 days.",
}
DECLINE = {"key": "decline", "label": "Do not accept: keep the case open"}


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
        self.reads = 0

    async def execute(self, _stmt: Any) -> _Result:
        self.reads += 1
        return _Result(self.case if self.reads == 1 else list(self.events))

    def add(self, row: Any) -> None:
        self.added.append(row)
        if isinstance(row, CtemCaseEvent):
            self.events.append(row)


@pytest.fixture(autouse=True)
def _no_open_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, _case_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _none)


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The case page's write, its rules checked; no owner given keeps the case's owner, a team or a person."""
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
        db.add(
            CtemCaseEvent(
                case_id=case.id,
                actor=kw["actor"],
                kind="state",
                from_value=case.state,
                to_value=kw["state"],
                reason=kw["reason"],
                at=kw["now"],
            )
        )
        case.state = kw["state"]
        case.owner_user_id = owner
        case.accepted_reason = kw["reason"]
        case.accepted_until = kw["accepted_until"]
        return case

    monkeypatch.setattr(ctem_cases_store, "update_case", _update_case)
    return calls


def _waiting_case(*, team: uuid.UUID | None = None) -> tuple[CtemCase, list[CtemCaseEvent]]:
    case = CtemCase(id=uuid.uuid4(), title="Accept the exposure of portal", state="waiting_decision")
    case.owner_group_id = team
    waited = CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="gate",
        at=NOW - timedelta(hours=1),
        from_value=GATE,
        to_value="waited",
        reason=PERSON,
    )
    return case, [waited]


async def _answer(
    option: dict[str, Any],
    *,
    by: str = PERSON,
    from_card: bool = True,
    text: str | None = None,
    team: uuid.UUID | None = None,
) -> tuple[CtemCase, _Session, Any]:
    case, events = _waiting_case(team=team)
    db = _Session(case, events)
    item = SimpleNamespace(correlation_key=f"ctem:accept-risk:{case.id}", status="open", result=None)
    accepting = from_card and accepts_risk_option(item.correlation_key, option)
    reason, until = answer.option_acceptance(GATE, option, text=text, accepted_until=None, now=NOW)
    await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option=option["key"],
        label=option.get("label"),
        by=by,
        now=NOW,
        reason=reason if accepting else None,
        accepted_until=until if accepting else None,
        from_card=accepting,
    )
    return case, db, item


def test_the_accept_risk_gate_is_an_accept_gate() -> None:
    gates = answer.ACCEPT_GATES
    assert gates == {answer.REMEDIATION_GATE, answer.ACCEPT_RISK_GATE}
    case_id = uuid.uuid4()
    assert accepts_risk_option(f"ctem:accept-risk:{case_id}", ACCEPT_90D)
    assert not accepts_risk_option(f"ctem:accept-risk:{case_id}", DECLINE)


@pytest.mark.parametrize(
    ("option", "days"),
    [
        (ACCEPT_90D, 90),
        ({"key": "accept_30d", "label": "Accept the risk"}, 30),
        ({"key": "accept", "label": "Accept the risk, review in 45 days"}, 45),
        ({"key": "accept_risk", "label": "Accept the risk"}, rules.DEFAULT_MAX_ACCEPTANCE.days),
    ],
)
def test_the_option_carries_the_review_date(option: dict[str, Any], days: int) -> None:
    _reason, until = answer.option_acceptance(GATE, option, text=None, accepted_until=None, now=NOW)
    assert until == datetime(2026, 12, 13, 23, 59, 59, tzinfo=UTC) + timedelta(days=days)


def test_the_reason_is_the_typed_text_else_the_proposed_reason_else_the_label_never_the_effect() -> None:
    # #5939: the effect says what the click does, never why the risk is accepted.
    typed, _ = answer.option_acceptance(GATE, ACCEPT_90D, text="  WAF rule  ", accepted_until=None, now=NOW)
    proposed, _ = answer.option_acceptance(
        GATE, ACCEPT_90D, text=None, accepted_until=None, now=NOW, proposed=" Internal only "
    )
    carried, _ = answer.option_acceptance(GATE, ACCEPT_90D, text=None, accepted_until=None, now=NOW)
    labelled, _ = answer.option_acceptance(GATE, {"key": "accept"}, text="", accepted_until=None, now=NOW)
    assert (typed, proposed, carried, labelled) == ("WAF rule", "Internal only", ACCEPT_90D["label"], None)


def test_the_remediation_card_keeps_what_the_person_sent() -> None:
    until = NOW + timedelta(days=10)
    assert answer.option_acceptance(
        answer.REMEDIATION_GATE, ACCEPT_90D, text=" Compensating control ", accepted_until=until, now=NOW
    ) == ("Compensating control", until)
    assert answer.option_acceptance(answer.REMEDIATION_GATE, ACCEPT_90D, text=None, accepted_until=None, now=NOW) == (
        None,
        None,
    )


@pytest.mark.asyncio
async def test_accept_90d_moves_the_case_to_accepted_risk_as_the_person(writes: list[dict[str, Any]]) -> None:
    case, db, item = await _answer(ACCEPT_90D)
    assert case.state == "accepted_risk"
    assert case.accepted_reason == ACCEPT_90D["label"]
    assert case.accepted_until == datetime(2027, 3, 13, 23, 59, 59, tzinfo=UTC)
    assert writes[0]["actor_kind"] == "user" and writes[0]["actor"] == PERSON
    states = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert [(s.from_value, s.to_value) for s in states] == [("waiting_decision", "accepted_risk")]
    gates = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert gates and gates[-1].to_value == "answered"
    assert item.status == "done" and "2027-03-13" in item.result


@pytest.mark.asyncio
async def test_accept_works_on_a_team_owned_case(writes: list[dict[str, Any]]) -> None:
    team = uuid.uuid4()
    case, _db, _item = await _answer(ACCEPT_90D, team=team)
    assert case.state == "accepted_risk" and case.owner_group_id == team


@pytest.mark.asyncio
async def test_a_decline_keeps_todays_behaviour(writes: list[dict[str, Any]]) -> None:
    case, db, item = await _answer(DECLINE)
    assert case.state == "waiting_decision" and not writes and item.status == "open"
    gates = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert gates and gates[-1].to_value == "answered"


@pytest.mark.asyncio
async def test_an_agent_never_accepts_the_risk(writes: list[dict[str, Any]]) -> None:
    with pytest.raises(rules.CaseRuleError, match=re.escape(answer.ACCEPT_NEEDS_PERSON)):
        await _answer(ACCEPT_90D, by="agent:triage")
    assert not writes


@pytest.mark.asyncio
async def test_an_accept_outside_the_card_still_moves_nothing(writes: list[dict[str, Any]]) -> None:
    case, _db, item = await _answer(ACCEPT_90D, from_card=False)
    assert case.state == "waiting_decision" and not writes and item.status == "open"
