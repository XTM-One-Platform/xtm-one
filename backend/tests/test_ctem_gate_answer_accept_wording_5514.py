# SPDX-License-Identifier: Apache-2.0

"""#5514: plain accept wordings are read as an accept, and the boot repair hands back cases waiting on nothing.

Before, "I think this is acceptable, close the case." was not read as an accept (the matcher knew only
"accept the risk" and "risk accepted"), a trailing context clause ("it would be fixed later") refused a
clear accept, and the boot repair left a case in ``waiting_decision`` with every gate answered and
nothing pending. Now the matcher reads plain accept wordings, the question and condition check is
scoped to the clause that accepts, and :func:`repair` moves such a case to ``analyzing``.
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
from app.services.ctem.scoping import accept_answers
from app.services.work_item import accepts_as_person, accepts_risk_text, answered_as_person

NOW = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = answer.REMEDIATION_GATE
PLAIN = "I think this is acceptable, close the case."


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def first(self) -> Any:
        return self._value[0] if isinstance(self._value, list) and self._value else None

    def all(self) -> Any:
        return self._value

    def __iter__(self) -> Any:
        return iter(self._value)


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
    return CtemCase(id=uuid.uuid4(), title="Exposure of a dev server", state=state, state_since=NOW)


def _gate(
    case: CtemCase, outcome: str, at: datetime, *, gate: str = GATE, by: str | None = PERSON, option: str | None = None
) -> Any:
    return CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="gate",
        at=at,
        from_value=gate,
        to_value=outcome,
        reason=by,
        evidence=option,
    )


def _request(case: CtemCase, state: str, what: str, at: datetime) -> Any:
    return CtemCaseEvent(case_id=case.id, actor="agent", kind="evidence_request", at=at, to_value=state, reason=what)


@pytest.mark.parametrize(
    ("text", "accepts"),
    [
        # Plain accept wordings (#5514).
        (PLAIN, True),
        ("acceptable risk", True),
        ("Acceptable", True),
        ("we accept it", True),
        ("accepted", True),
        ("OK, accepted.", True),
        ("This risk is acceptable for a lab host.", True),
        ("It's accepted, close it", True),
        ("We accept this", True),
        # A trailing context clause is not a condition (#5514).
        ("we accept the risk, it would be fixed later", True),
        ("we accept the risk, it would be fixed with the platform project", True),
        ("Close, we accept the risk, it will be updated along the way.", True),
        ("This is a dev server, we accept the risk.", True),
        # Refusals, questions and conditions on the accept itself still refuse.
        ("we do not accept the risk", False),
        ("This is not acceptable", False),
        ("Unacceptable, patch it", False),
        ("We don't accept it", False),
        ("We won't accept that risk", False),
        ("can we accept the risk?", False),
        ("Is this acceptable?", False),
        ("accept the risk if X", False),
        ("We accept the risk if the server stays internal", False),
        ("We accept the risk, if it stays internal", False),
        ("Unless it reaches production, we accept the risk", False),
        # A condition that does not open its own clause (#5514 review).
        ("Accepted, but only if it stays internal", False),
        ("We accept the risk, however, if it reaches production we patch", False),
        ("We accept the risk as long as it stays internal", False),
        ("We accept the risk provided it is patched next quarter", False),
        ("Acceptable assuming the host stays offline", False),
        # A condition in another sentence is context.
        ("We accept the risk. Tell me if anything changes.", True),
        ("We could accept the risk", False),
        ("Maybe acceptable", False),
        # No accept at all.
        ("Please patch it this week", False),
        ("accept", False),
        ("Accept the change request", False),
        ("The acceptance criteria are in the ticket", False),
        ("", False),
        (None, False),
    ],
)
def test_free_text_reads_the_persons_accept(text: str | None, accepts: bool) -> None:
    assert accept_answers.text_accepts_risk(text) is accepts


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


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [PLAIN, "we accept the risk, it would be fixed later"])
async def test_a_plain_accept_moves_the_case_to_accepted_risk_as_the_person(
    writes: list[dict[str, Any]], text: str
) -> None:
    case, _db, _item = await _answer_text(text)
    assert case.state == "accepted_risk"
    assert case.accepted_reason == " ".join(text.split())
    assert case.accepted_until == datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE
    assert writes[0]["actor_kind"] == "user" and writes[0]["actor"] == PERSON


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["we do not accept the risk", "can we accept the risk?", "accept the risk if X"])
async def test_a_refusal_question_or_condition_hands_the_case_back(writes: list[dict[str, Any]], text: str) -> None:
    case, _db, _item = await _answer_text(text)
    assert not writes and case.state == "analyzing"


@pytest.mark.asyncio
async def test_the_same_text_by_a_delegated_agent_accepts_nothing(writes: list[dict[str, Any]]) -> None:
    case, _db, item = await _answer_text(PLAIN, acting_as="agent:delegate")
    assert not writes and case.state != "accepted_risk"
    assert item.status == "open"


@pytest.mark.asyncio
async def test_the_repair_applies_a_pre_deploy_plain_accept_once(writes: list[dict[str, Any]]) -> None:
    case = _case()
    answered_at = NOW - timedelta(days=1)
    events = [_gate(case, "waited", NOW - timedelta(days=2)), _gate(case, "answered", answered_at)]
    payload = {"answer": {"text": PLAIN, "answered_at": answered_at.isoformat(), "answered_by": PERSON}}
    assert await answer._apply_missed_accept(cast(AsyncSession, _Session([], [payload])), case, events, now=NOW)
    assert case.state == "accepted_risk" and case.accepted_reason == PLAIN
    assert writes[0]["actor"] == PERSON and writes[0]["actor_kind"] == "user"
    assert not await answer._apply_missed_accept(cast(AsyncSession, _Session([], [])), case, events, now=NOW)
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_the_repair_leaves_a_delegated_plain_accept(writes: list[dict[str, Any]]) -> None:
    case = _case()
    answered_at = NOW - timedelta(days=1)
    payload = {"answer": {"text": PLAIN, "answered_at": answered_at.isoformat(), "actor": "agent:delegate"}}
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([], [payload])), case, [_gate(case, "answered", answered_at)], now=NOW
    )
    assert not writes


# --- the boot repair: a case every gate of which is answered and nothing open waits on nobody ----------


class _RepairDb:
    """Serves the case ids, the cases, the gate events, then the decision payloads and evidence requests."""

    def __init__(self, case: CtemCase, events: list[Any], *, payloads: list[Any], requests: list[Any]) -> None:
        self.case, self.events, self.payloads, self.requests = case, events, payloads, requests
        self.reads = 0
        self.added: list[Any] = []

    async def execute(self, stmt: Any) -> _Result:
        self.reads += 1
        if self.reads == 1:
            return _Result([self.case.id])
        if self.reads == 2:
            return _Result([self.case])
        if "decisions" in str(stmt):
            # The asked cards (#5966): none recorded for this case.
            return _Result([])
        if "work_items" in str(stmt):
            return _Result(self.payloads)
        if "evidence_request" in stmt.compile().params.values():
            return _Result(self.requests)
        return _Result(self.events)

    def add(self, row: Any) -> None:
        self.added.append(row)


@pytest.fixture
def no_pairing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(answer, "_pair_with_answer", _none)
    monkeypatch.setattr(answer, "_end_withdrawn", _none)


def _answered_case(text: str) -> tuple[CtemCase, list[Any], list[Any]]:
    case = _case()
    answered_at = NOW - timedelta(days=1)
    events = [_gate(case, "waited", NOW - timedelta(days=2)), _gate(case, "answered", answered_at)]
    return case, events, [{"answer": {"text": text, "answered_at": answered_at.isoformat()}}]


@pytest.mark.asyncio
async def test_the_repair_hands_back_an_answered_case_waiting_on_nothing(
    writes: list[dict[str, Any]], no_pairing: None
) -> None:
    case, events, payloads = _answered_case("Please patch it this week.")
    db: Any = _RepairDb(case, events, payloads=payloads, requests=[])
    totals = await answer.repair(db, now=NOW)
    assert totals["missed_accepts_applied"] == 0
    assert totals["answered_cases_handed_back"] == 1
    assert case.state == "analyzing" and not writes
    [moved] = [r for r in db.added if getattr(r, "kind", None) == "state"]
    assert (moved.from_value, moved.to_value) == ("waiting_decision", "analyzing")
    # Idempotent: the case no longer waits on a decision.
    again: Any = _RepairDb(case, events, payloads=payloads, requests=[])
    assert (await answer.repair(again, now=NOW))["answered_cases_handed_back"] == 0


@pytest.mark.asyncio
async def test_the_repair_applies_the_widened_accept_instead_of_handing_back(
    writes: list[dict[str, Any]], no_pairing: None
) -> None:
    case, events, payloads = _answered_case(PLAIN)
    db: Any = _RepairDb(case, events, payloads=payloads, requests=[])
    totals = await answer.repair(db, now=NOW)
    assert totals["missed_accepts_applied"] == 1 and totals["answered_cases_handed_back"] == 0
    assert case.state == "accepted_risk" and writes[0]["actor"] == PERSON


@pytest.mark.asyncio
async def test_the_repair_leaves_a_case_with_an_open_decision(
    writes: list[dict[str, Any]], no_pairing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _other(_db: Any, case_id: str) -> set[str]:
        return {f"ctem:validation:{case_id}"}

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _other)
    case, events, payloads = _answered_case("Please patch it this week.")
    db: Any = _RepairDb(case, events, payloads=payloads, requests=[])
    assert (await answer.repair(db, now=NOW))["answered_cases_handed_back"] == 0
    assert case.state == "waiting_decision" and db.added == []


@pytest.mark.asyncio
async def test_the_repair_leaves_a_case_with_an_open_evidence_request(
    writes: list[dict[str, Any]], no_pairing: None
) -> None:
    case, events, payloads = _answered_case("Please patch it this week.")
    request = _request(case, "open", "the server's exposure", NOW - timedelta(hours=2))
    db: Any = _RepairDb(case, events, payloads=payloads, requests=[request])
    assert (await answer.repair(db, now=NOW))["answered_cases_handed_back"] == 0
    assert case.state == "waiting_decision" and db.added == []


@pytest.mark.asyncio
async def test_the_repair_leaves_a_gate_still_waiting(writes: list[dict[str, Any]]) -> None:
    case = _case()
    events = [
        _gate(case, "waited", NOW - timedelta(days=3)),
        _gate(case, "answered", NOW - timedelta(days=2)),
        _gate(case, "waited", NOW - timedelta(days=1), gate="ctem.validation.non_readonly"),
    ]
    assert not await answer._hand_back_answered(cast(AsyncSession, _Session([])), case, events, set(), now=NOW)
    # The same wait paired with its answer in this pass counts as answered.
    assert await answer._hand_back_answered(
        cast(AsyncSession, _Session([])), case, events, {"ctem.validation.non_readonly"}, now=NOW
    )
    assert case.state == "analyzing"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["analyzing", "remediating", "accepted_risk"])
async def test_the_hand_back_touches_only_waiting_decision(state: str) -> None:
    case = _case(state)
    events = [_gate(case, "answered", NOW - timedelta(days=1))]
    assert not await answer._hand_back_answered(cast(AsyncSession, _Session([])), case, events, set(), now=NOW)
    assert case.state == state


def test_the_repair_version_is_bumped() -> None:
    assert int(answer.UPGRADE_REPAIR_VERSION) >= 5514
    assert answer.UPGRADE_MARKER_KEY.endswith(f":{answer.UPGRADE_REPAIR_VERSION}")
