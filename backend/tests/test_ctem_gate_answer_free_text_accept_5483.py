# SPDX-License-Identifier: Apache-2.0

"""#5483: a person's accept on ``ctem.remediation.decision`` is applied from any channel, free text included.

Before, the remediation decision accepted the risk only from an option on the web card: a person who
answered in free text ("This is a dev server, we accept the risk") left the case in
``waiting_decision`` with the gate paired and nothing pending, and the "Gate answered" run was refused
("only a person accepts risk"). Now the person's recorded accept is applied as that person (option or
free text, any channel that records the answer as the person, never a delegated agent); a free-text
answer that applies nothing hands the case back to ``analyzing`` for the run; the boot repair applies
the accepts answered before the fix, whatever status the old code left the case in.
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
from app.services.ctem.scoping import accept_answers
from app.services.work_item import accepts_as_person, accepts_risk_text, answered_as_person

NOW = datetime(2026, 12, 14, 11, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = answer.REMEDIATION_GATE
ACCEPT_TEXT = "This is a dev server, we accept the risk. And it will be part of a larger project."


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
    """Answers each read with the next queued value; records every row added."""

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
    """The case page's write, its rules checked."""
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


def _case(state: str = "waiting_decision") -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Exposure of a dev server", state=state)


def _gate(case: CtemCase, outcome: str, at: datetime, *, by: str | None = PERSON, option: str | None = None) -> Any:
    return CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="gate",
        at=at,
        from_value=GATE,
        to_value=outcome,
        reason=by,
        evidence=option,
    )


async def _answer_text(text: str, *, uid: str | None = PERSON, acting_as: str | None = None) -> tuple[Any, Any, Any]:
    """A free-text answer as ``answer_work_item`` gives it, on a channel that is not the card."""
    case = _case()
    db = _Session(case, [_gate(case, "waited", NOW - timedelta(hours=1))])
    item = SimpleNamespace(correlation_key=f"ctem:remediation:{case.id}", status="open", result=None)
    by_person = answered_as_person(uuid.UUID(uid) if uid else None, acting_as)
    accepting = accepts_as_person(item.correlation_key, from_card=False, by_person=by_person) and accepts_risk_text(
        item.correlation_key, text
    )
    reason, until = answer.option_acceptance(GATE, {"key": ""}, text=text, accepted_until=None, now=NOW, carried=True)
    if accepting:
        answer.check_acceptance(by=uid, reason=reason, accepted_until=until)
    await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option="",
        label=None,
        by=uid,
        now=NOW,
        reason=reason if accepting else None,
        accepted_until=until if accepting else None,
        from_card=accepting,
        text=text,
    )
    return case, db, item


@pytest.mark.parametrize(
    ("text", "accepts"),
    [
        (ACCEPT_TEXT, True),
        ("Risk accepted until the migration.", True),
        ("I accept this risk for now", True),
        ("We accept the risks.", True),
        ("We do not accept the risk, fix it.", False),
        ("We won't accept that risk", False),
        ("Risk is not accepted", False),
        ("Please patch it this week", False),
        ("Can we accept the risk?", False),
        ("Should we accept the risk or patch it", False),
        ("We accept the risk if the server stays internal", False),
        ("We accept the risk unless it reaches production", False),
        ("Do we accept the risk here", False),
        ("accept", False),
        ("", False),
        (None, False),
    ],
)
def test_free_text_accepts_only_when_its_words_accept(text: str | None, accepts: bool) -> None:
    assert accept_answers.text_accepts_risk(text) is accepts


def test_free_text_counts_on_the_accept_gates_only() -> None:
    cid = uuid.uuid4()
    assert accepts_risk_text(f"ctem:remediation:{cid}", ACCEPT_TEXT)
    assert accepts_risk_text(f"ctem:accept-risk:{cid}", ACCEPT_TEXT)
    assert not accepts_risk_text(f"ctem:mobilize:{cid}", ACCEPT_TEXT)
    # An option decides when one was chosen: the text never overrides a decline.
    assert not answer.answer_accepts(GATE, "decline", "Do not accept", ACCEPT_TEXT)


@pytest.mark.asyncio
async def test_a_persons_free_text_accept_moves_the_case_to_accepted_risk(writes: list[dict[str, Any]]) -> None:
    case, db, item = await _answer_text(ACCEPT_TEXT)
    assert case.state == "accepted_risk"
    assert case.accepted_reason == " ".join(ACCEPT_TEXT.split())
    assert case.accepted_until == datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE
    assert writes[0]["actor_kind"] == "user" and writes[0]["actor"] == PERSON
    assert str(case.owner_user_id) == PERSON
    states = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert [(s.from_value, s.to_value) for s in states] == [("waiting_decision", "accepted_risk")]
    gates = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert gates and gates[-1].to_value == "answered"
    assert item.status == "done"


@pytest.mark.asyncio
async def test_an_option_accept_on_the_remediation_decision_off_the_card_accepts_too(
    writes: list[dict[str, Any]],
) -> None:
    case = _case()
    db = _Session(case, [_gate(case, "waited", NOW - timedelta(hours=1))])
    item = SimpleNamespace(correlation_key=f"ctem:remediation:{case.id}", status="open", result=None)
    chosen = {"key": "accept_risk", "label": "Accept the risk"}
    reason, until = answer.option_acceptance(GATE, chosen, text=None, accepted_until=None, now=NOW, carried=True)
    assert reason == "Accept the risk" and until is not None
    await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option="accept_risk",
        label="Accept the risk",
        by=PERSON,
        now=NOW,
        reason=reason,
        accepted_until=until,
        from_card=True,
    )
    assert case.state == "accepted_risk" and writes[0]["actor"] == PERSON


@pytest.mark.asyncio
async def test_the_same_answer_by_a_delegated_agent_accepts_nothing(writes: list[dict[str, Any]]) -> None:
    case, _db, item = await _answer_text(ACCEPT_TEXT, acting_as="agent:delegate")
    assert not writes and case.state != "accepted_risk"
    assert item.status == "open"
    # An agent's own id never accepts either.
    with pytest.raises(rules.CaseRuleError, match=re.escape(answer.ACCEPT_NEEDS_PERSON)):
        answer.check_acceptance(by="agent:triage", reason="x", accepted_until=NOW + timedelta(days=1))


@pytest.mark.asyncio
async def test_a_free_text_that_does_not_accept_never_leaves_the_case_waiting_on_nothing(
    writes: list[dict[str, Any]],
) -> None:
    case, db, _item = await _answer_text("Please patch it this week, the owner is on it.")
    assert not writes
    assert case.state == "analyzing"
    states = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert [(s.from_value, s.to_value) for s in states] == [("waiting_decision", "analyzing")]
    assert "free text" in (states[0].reason or "")


@pytest.mark.asyncio
async def test_a_free_text_with_another_decision_open_keeps_waiting(
    writes: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _other(_db: Any, case_id: str) -> set[str]:
        return {f"ctem:validation:{case_id}"}

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _other)
    case, _db, _item = await _answer_text("Please patch it this week.")
    assert case.state == "waiting_decision" and not writes


@pytest.mark.asyncio
@pytest.mark.parametrize("left_in", ["waiting_decision", "remediating"])
async def test_the_repair_applies_a_pre_deploy_free_text_accept_once(
    writes: list[dict[str, Any]], left_in: str
) -> None:
    case = _case(left_in)
    answered_at = NOW - timedelta(days=2)
    events = [_gate(case, "waited", NOW - timedelta(days=3)), _gate(case, "answered", answered_at, option=None)]
    payload = {"answer": {"text": ACCEPT_TEXT, "answered_at": answered_at.isoformat(), "answered_by": PERSON}}
    db = _Session([], [payload])
    assert await answer._apply_missed_accept(cast(AsyncSession, db), case, events, now=NOW)
    assert case.state == "accepted_risk" and case.accepted_reason == " ".join(ACCEPT_TEXT.split())
    assert case.accepted_until == datetime(2026, 12, 12, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE
    assert writes[0]["actor"] == PERSON and writes[0]["actor_kind"] == "user"
    # Idempotent: a second pass finds the case closed.
    assert not await answer._apply_missed_accept(cast(AsyncSession, _Session([], [])), case, events, now=NOW)
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_the_repair_applies_an_accept_risk_option_left_remediating_before_5170(
    writes: list[dict[str, Any]],
) -> None:
    case = _case("remediating")
    answered_at = NOW - timedelta(days=3)
    events = [
        _gate(case, "waited", NOW - timedelta(days=4)),
        _gate(case, "answered", answered_at, option="accept_risk"),
    ]
    payload = {"answer": {"option": "accept_risk", "label": "Accept the risk", "answered_at": answered_at.isoformat()}}
    assert await answer._apply_missed_accept(cast(AsyncSession, _Session([], [payload])), case, events, now=NOW)
    assert case.state == "accepted_risk" and writes[0]["actor"] == PERSON


@pytest.mark.asyncio
async def test_the_repair_leaves_refusals_delegates_and_later_closes(writes: list[dict[str, Any]]) -> None:
    answered_at = NOW - timedelta(days=2)
    refused = _case("waiting_decision")
    refusal = {"answer": {"text": "We do not accept the risk", "answered_at": answered_at.isoformat()}}
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([], [refusal])), refused, [_gate(refused, "answered", answered_at)], now=NOW
    )
    delegated = _case("waiting_decision")
    by_delegate = {"answer": {"text": ACCEPT_TEXT, "answered_at": answered_at.isoformat(), "actor": "agent:delegate"}}
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([], [by_delegate])), delegated, [_gate(delegated, "answered", answered_at)], now=NOW
    )
    by_agent = _case("waiting_decision")
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([], [])),
        by_agent,
        [_gate(by_agent, "answered", answered_at, by="agent:triage")],
        now=NOW,
    )
    reopened = _case("analyzing")
    closed_since = CtemCaseEvent(
        case_id=reopened.id, actor=PERSON, kind="state", from_value="analyzing", to_value="resolved", at=NOW
    )
    accepted = {"answer": {"text": ACCEPT_TEXT, "answered_at": answered_at.isoformat()}}
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([closed_since], [accepted])),
        reopened,
        [_gate(reopened, "answered", answered_at)],
        now=NOW,
    )
    assert not writes


def test_the_repair_version_is_bumped() -> None:
    assert int(answer.UPGRADE_REPAIR_VERSION) >= 5483
