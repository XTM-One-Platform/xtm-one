# SPDX-License-Identifier: Apache-2.0

"""#5174: accepting the risk on the remediation decision card records the accepted risk.

Since #5170 an accept answer started nothing and the person set Accepted risk again on the case
page. The card's accept option now carries a reason and a review date: ``apply_answer`` moves the
case ``waiting_decision -> accepted_risk`` as that person, through the case page's own write
(``ctem_cases_store.update_case``); without a reason or a date the answer is refused and nothing
changes; the other options behave as before, and an agent's answer never accepts the risk.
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
from app.services.ctem.scoping.pending_events import PendingEvents
from app.services.work_item import accepts_risk_option

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
UNTIL = datetime(2027, 1, 31, 23, 59, 59, tzinfo=UTC)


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
    """The case page's write, its rules checked and its fields set; the side-findings pass left out."""
    calls: list[dict[str, Any]] = []

    async def _update_case(db: Any, case: CtemCase, **kw: Any) -> CtemCase:
        # As the store does: no owner given keeps the case's owner, a team or a person (#5271).
        owner = kw["owner_user_id"] if kw["owner_user_id"] is not None else case.owner_user_id
        owned = owner if owner is not None else case.owner_group_id
        rules.check_transition(
            current=case.state,
            target=kw["state"],
            actor_kind=kw["actor_kind"],
            owner_user_id=owned,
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


def _waiting_case() -> tuple[CtemCase, list[CtemCaseEvent]]:
    case = CtemCase(id=uuid.uuid4(), title="Close the exposure of portal", state="waiting_decision")
    waited = CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="gate",
        at=NOW - timedelta(hours=1),
        from_value="ctem.remediation.decision",
        to_value="waited",
        reason=PERSON,
    )
    return case, [waited]


async def _answer(
    option: str,
    *,
    reason: str | None = None,
    until: datetime | None = None,
    by: str = PERSON,
    from_card: bool = True,
    label: str | None = None,
) -> tuple[CtemCase, _Session, Any]:
    case, events = _waiting_case()
    db = _Session(case, events)
    item = SimpleNamespace(correlation_key=f"ctem:remediation:{case.id}", status="open", result=None)
    await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option=option,
        label=label,
        by=by,
        now=NOW,
        reason=reason,
        accepted_until=until,
        from_card=from_card,
    )
    return case, db, item


@pytest.mark.asyncio
async def test_accept_with_reason_and_date_records_the_accepted_risk(writes: list[dict[str, Any]]) -> None:
    case, db, item = await _answer("accept_risk", reason="  Compensating WAF rule in place  ", until=UNTIL)
    assert case.state == "accepted_risk"
    assert case.accepted_reason == "Compensating WAF rule in place"
    assert case.accepted_until == UNTIL
    # The person who answered accepts, and owns the case when it had no owner.
    assert writes[0]["actor_kind"] == "user" and writes[0]["actor"] == PERSON
    assert str(case.owner_user_id) == PERSON
    states = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert [(s.from_value, s.to_value) for s in states] == [("waiting_decision", "accepted_risk")]
    # The wait is paired and the decision ends done with what it recorded.
    gates = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert gates and gates[-1].to_value == "answered"
    assert item.status == "done" and "2027-01-31" in item.result


@pytest.mark.asyncio
async def test_accept_queues_its_case_events_for_the_caller_to_publish(writes: list[dict[str, Any]]) -> None:
    # The case page's write queues the owner change and the side findings' outcomes on the caller's
    # PendingEvents; answer_work_item publishes them after its commit, as the case PATCH route does.
    case, events = _waiting_case()
    db = _Session(case, events)
    item = SimpleNamespace(correlation_key=f"ctem:remediation:{case.id}", status="open", result=None)
    pending = PendingEvents()
    await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option="accept_risk",
        label=None,
        by=PERSON,
        now=NOW,
        reason="Compensating control",
        accepted_until=UNTIL,
        from_card=True,
        pending=pending,
    )
    assert case.state == "accepted_risk"
    assert writes[0]["events"] is pending


@pytest.mark.asyncio
async def test_accept_keeps_the_owner_the_case_has(writes: list[dict[str, Any]]) -> None:
    case, events = _waiting_case()
    owner = uuid.uuid4()
    case.owner_user_id = owner
    db = _Session(case, events)
    item = SimpleNamespace(correlation_key=f"ctem:remediation:{case.id}", status="open", result=None)
    await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option="accept",
        label=None,
        by=PERSON,
        now=NOW,
        reason="Out of scope",
        accepted_until=UNTIL,
        from_card=True,
    )
    assert case.state == "accepted_risk" and case.owner_user_id == owner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "until", "message"),
    [
        (None, UNTIL, answer.ACCEPT_NEEDS_REASON),
        ("   ", UNTIL, answer.ACCEPT_NEEDS_REASON),
        ("Compensating control", None, answer.ACCEPT_NEEDS_DATE),
    ],
)
async def test_accept_without_reason_or_date_is_refused_and_nothing_changes(
    writes: list[dict[str, Any]], reason: str | None, until: datetime | None, message: str
) -> None:
    case, events = _waiting_case()
    db = _Session(case, events)
    item = SimpleNamespace(correlation_key=f"ctem:remediation:{case.id}", status="open", result=None)
    with pytest.raises(rules.CaseRuleError, match=re.escape(message)):
        await answer.apply_answer(
            cast(AsyncSession, db),
            item,
            option="accept_risk",
            label=None,
            by=PERSON,
            now=NOW,
            reason=reason,
            accepted_until=until,
            from_card=True,
        )
    assert case.state == "waiting_decision" and not db.added and db.reads == 0 and not writes
    assert item.status == "open"


@pytest.mark.asyncio
async def test_a_date_past_the_default_one_is_the_person_s_to_give(writes: list[dict[str, Any]]) -> None:
    """#6744: 90 days is the default, no longer a limit."""
    far = NOW + timedelta(days=200)
    await _answer("accept_risk", reason="Later", until=far)
    assert [write["accepted_until"] for write in writes] == [far]


@pytest.mark.asyncio
async def test_an_agent_never_accepts_the_risk(writes: list[dict[str, Any]]) -> None:
    with pytest.raises(rules.CaseRuleError, match=answer.ACCEPT_NEEDS_PERSON):
        await _answer("accept_risk", reason="Agent thinks so", until=UNTIL, by="agent:triage")
    assert not writes


@pytest.mark.asyncio
async def test_an_accept_outside_the_card_still_moves_nothing(writes: list[dict[str, Any]]) -> None:
    # The #5170 behaviour stays for any answer that is not a person's card answer (a chat, an agent tool).
    case, _db, item = await _answer("accept_risk", reason="r", until=UNTIL, from_card=False)
    assert case.state == "waiting_decision" and not writes and item.status == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize(("option", "state"), [("approve", "remediating"), ("decline", "waiting_decision")])
async def test_the_other_options_behave_as_before(writes: list[dict[str, Any]], option: str, state: str) -> None:
    case, _db, _item = await _answer(option, label="Approve the remediation" if option == "approve" else None)
    assert case.state == state and not writes


def test_only_the_remediation_decisions_accept_option_takes_reason_and_date() -> None:
    case_id = uuid.uuid4()
    assert accepts_risk_option(f"ctem:remediation:{case_id}", {"key": "accept_risk", "label": "Accept the risk"})
    assert accepts_risk_option(f"ctem:remediation:{case_id}", {"key": "keep", "label": "Accept the risk: no change"})
    assert not accepts_risk_option(f"ctem:remediation:{case_id}", {"key": "approve", "label": "Approve"})
    assert not accepts_risk_option("dev:other", {"key": "accept_risk", "label": "Accept the risk"})
