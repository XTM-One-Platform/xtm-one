# SPDX-License-Identifier: Apache-2.0

"""#6001: a person's answered accept is applied as Accepted risk in that person's name, on any CTEM gate.

Before, an accept answered on a gate outside ``ACCEPT_GATES`` (``ctem.mobilize``) handed the case back to
``analyzing``; the "Gate answered" run's ``update_ctem_case(state=accepted_risk)`` was refused ("only a person
accepts risk") and a second card asked the same person again. Now the answer itself moves the case to
``accepted_risk`` as the person, with the person's words (never the option's label), the run may apply an
answered accept it interprets with ``decision_item_id``, the same path edits the reason of an accepted case,
and the boot repair applies the accepts left open. An agent still never accepts on its own initiative.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import builtin_agents
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as ctem_cases_store
from app.services.ctem.cases import open_gates
from app.services.ctem.decisions import gate_answer as answer
from app.services.ctem.scoping import accept_answers
from app.services.work_item import accepts_as_person, accepts_risk_option, accepts_risk_text

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
AGENT = "agent:ctem-loop"
MOBILIZE = "ctem.mobilize"
WORDS = "We don't care, developer tool. We accept risk."


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def first(self) -> Any:
        return self._value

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
    """The case page's write, its rules checked (the accept-answered flag passed through)."""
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
            acceptance_answered=kw.get("acceptance_answered", False),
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
                evidence=kw.get("evidence"),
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
    return CtemCase(id=uuid.uuid4(), title="Exposure of a developer tool", state=state, state_since=NOW)


def _gate(case: CtemCase, outcome: str, at: datetime, *, option: str | None = None, gate: str = MOBILIZE) -> Any:
    return CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="gate",
        at=at,
        from_value=gate,
        to_value=outcome,
        reason=PERSON,
        evidence=option,
    )


async def _answer(case: CtemCase, *, option: str = "", label: str | None = None, text: str | None = None) -> Any:
    """An answer as ``answer_work_item`` gives it on the mobilize card, recorded as the person."""
    db = _Session(case, [_gate(case, "waited", NOW - timedelta(hours=1))])
    item = SimpleNamespace(id=uuid.uuid4(), correlation_key=f"ctem:f2:mobilize:{case.id}", status="open", result=None)
    chosen = {"key": option, "label": label} if option else None
    accepting = accepts_as_person(item.correlation_key, from_card=False, by_person=True) and (
        accepts_risk_option(item.correlation_key, chosen) if chosen else accepts_risk_text(item.correlation_key, text)
    )
    reason, until = answer.option_acceptance(
        MOBILIZE, chosen or {"key": ""}, text=text, accepted_until=None, now=NOW, carried=True
    )
    await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option=option,
        label=label,
        by=PERSON,
        now=NOW,
        reason=reason if accepting else None,
        accepted_until=until if accepting else None,
        from_card=accepting,
        text=text,
    )
    return db, item


# 1. What accepts the risk on a gate not built to accept ---------------------------------------------------------


def test_an_accept_reads_on_every_ctem_gate_but_only_when_it_names_the_risk() -> None:
    assert answer.answer_accepts(MOBILIZE, "accept_risk", "Accept the risk")
    assert answer.answer_accepts(MOBILIZE, "keep", "Accept the risk until the next review")
    assert answer.answer_accepts(MOBILIZE, None, None, WORDS)
    # A bare accept on a close or a review card accepts what the card proposes, never the risk.
    assert not answer.answer_accepts("ctem.close_without_retest", "accept", "Accept")
    assert not answer.answer_accepts("ctem.analyst_review", None, None, "accepted")
    assert not answer.answer_accepts(MOBILIZE, "approve", "Approve the patch")
    assert not answer.answer_accepts(MOBILIZE, None, None, "We do not accept the risk")
    assert not answer.answer_accepts("dev.other", "accept_risk", "Accept the risk")
    # The accept gates keep their own reading (#5445): every option but a decline is the accept there.
    assert answer.answer_accepts(answer.ACCEPT_RISK_GATE, "set_now", "Set it now")


def test_a_mobilize_accept_is_the_persons_on_every_channel_never_a_delegates() -> None:
    key = f"ctem:f2:mobilize:{uuid.uuid4()}"
    assert accepts_as_person(key, from_card=False, by_person=True)
    assert not accepts_as_person(key, from_card=False, by_person=False)
    assert accepts_risk_option(key, {"key": "accept_risk", "label": "Accept the risk"})
    assert accepts_risk_text(key, WORDS)


# 2. The answer applies it, as the person ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_accept_option_on_mobilize_accepts_as_the_person_never_with_the_option_text(
    writes: list[dict[str, Any]],
) -> None:
    case = _case()
    _db, item = await _answer(case, option="accept_risk", label="Accept the risk")
    assert case.state == "accepted_risk"
    assert writes[0]["actor"] == PERSON and writes[0]["actor_kind"] == "user"
    assert case.accepted_reason not in ("Accept the risk", "accept_risk")
    assert case.accepted_reason == accept_answers.ANSWERED_ACCEPT_REASON.format(gate=MOBILIZE)
    assert case.accepted_until == datetime(2026, 12, 17, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE
    assert str(case.owner_user_id) == PERSON and item.status == "done"
    assert f"decision {item.id}" in str(writes[0]["evidence"])


@pytest.mark.asyncio
async def test_a_free_text_accept_on_mobilize_keeps_the_persons_words(writes: list[dict[str, Any]]) -> None:
    case = _case()
    db, _item = await _answer(case, text=WORDS)
    assert case.state == "accepted_risk" and case.accepted_reason == WORDS
    states = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert [(s.from_value, s.to_value) for s in states] == [("waiting_decision", "accepted_risk")]


@pytest.mark.asyncio
async def test_a_mobilize_answer_that_does_not_accept_hands_the_case_back(writes: list[dict[str, Any]]) -> None:
    case = _case()
    await _answer(case, text="Please patch it this week.")
    assert case.state == "analyzing" and not writes


# 3. The agent's path: only a person's answered accept, named ---------------------------------------------------


def test_the_rule_refuses_an_agents_accept_without_an_answered_accept() -> None:
    kw: dict[str, Any] = {
        "current": "analyzing",
        "target": "accepted_risk",
        "actor_kind": "agent",
        "owner_user_id": PERSON,
        "reason": "developer tool",
        "accepted_until": NOW + timedelta(days=30),
        "now": NOW,
    }
    with pytest.raises(rules.CaseRuleError, match=re.escape(rules.ONLY_A_PERSON_ACCEPTS)):
        rules.check_transition(**kw)
    rules.check_transition(**kw, acceptance_answered=True)
    # An accepted case's reason is edited only through an answered accept (#5966).
    kw["current"] = "accepted_risk"
    with pytest.raises(rules.CaseRuleError, match="already accepted_risk"):
        rules.check_transition(**{**kw, "actor_kind": "user"})
    rules.check_transition(**kw, acceptance_answered=True)


def _decision(case: CtemCase, *, by: str | None = PERSON, said: dict[str, Any] | None = None) -> tuple[Any, Any]:
    said = said if said is not None else {"text": WORDS}
    item = SimpleNamespace(id=uuid.uuid4(), correlation_key=f"ctem:f2:mobilize:{case.id}", payload={"answer": said})
    decision = SimpleNamespace(
        status="answered",
        answered_by=uuid.UUID(by) if by else None,
        answer=said,
        answered_at=NOW - timedelta(hours=2),
    )
    return item, decision


@pytest.mark.asyncio
async def test_an_answered_accept_gives_the_person_their_words_and_a_review_date() -> None:
    case = _case("analyzing")
    item, decision = _decision(case)
    reason, until, accepted = await answer.answered_acceptance(
        cast(AsyncSession, _Session(item, decision, [], [])), case, str(item.id), now=NOW
    )
    assert str(accepted.by) == PERSON and reason == WORDS and accepted.item == item.id
    assert until == datetime(2026, 12, 17, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("why", "build"),
    [
        ("no decision_item_id given", lambda c: (None, None, "")),
        ("not answered by a person", lambda c: (*_decision(c, by=None), None)),
        # #6279: free text is the agent's to read; an option that is not an accept still refuses.
        (
            "not answered with an accept",
            lambda c: (*_decision(c, said={"option": "approve", "label": "Approve"}), None),
        ),
        ("on a person's behalf", lambda c: (*_decision(c, said={"text": WORDS, "actor": "agent:x"}), None)),
    ],
)
async def test_the_agent_path_is_refused_without_a_persons_answered_accept(why: str, build: Any) -> None:
    case = _case("analyzing")
    item, decision, given = build(case)
    db = _Session(item, decision, [], [])
    with pytest.raises(rules.CaseRuleError, match=re.escape(why)) as refused:
        await answer.answered_acceptance(
            cast(AsyncSession, db), case, given if given is not None else str(item.id), now=NOW
        )
    assert str(refused.value).startswith(rules.ONLY_A_PERSON_ACCEPTS)
    assert case.state == "analyzing" and not db.added


@pytest.mark.asyncio
async def test_a_decision_already_applied_is_never_applied_twice() -> None:
    case = _case("analyzing")
    item, decision = _decision(case)
    applied = CtemCaseEvent(
        case_id=case.id,
        actor=PERSON,
        kind="state",
        to_value="accepted_risk",
        evidence=answer.ANSWERED_ACCEPT_EVIDENCE.format(agent=AGENT, person=PERSON, item=item.id),
        at=NOW,
    )
    with pytest.raises(rules.CaseRuleError, match="already applied"):
        await answer.answered_acceptance(
            cast(AsyncSession, _Session(item, decision, [applied], [])), case, str(item.id), now=NOW
        )


# 4. An accepted case's reason, edited by a person's answered decision ------------------------------------------


@pytest.mark.asyncio
async def test_a_persons_answer_edits_the_reason_of_an_accepted_case_with_one_history_event() -> None:
    case = _case("accepted_risk")
    case.owner_user_id = uuid.UUID(PERSON)
    case.accepted_reason, case.accepted_until = "Accept the risk", NOW + timedelta(days=10)
    accepted_since = NOW - timedelta(days=5)
    case.state_since = accepted_since
    db = _Session()
    await ctem_cases_store.update_case(
        cast(AsyncSession, db),
        case,
        actor=PERSON,
        actor_kind="agent",
        state="accepted_risk",
        reason=WORDS,
        accepted_until=NOW + timedelta(days=60),
        now=NOW,
        acceptance_answered=True,
    )
    assert case.accepted_reason == WORDS and case.accepted_until == NOW + timedelta(days=60)
    assert case.state_since == accepted_since
    states = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert [(s.from_value, s.to_value, s.reason) for s in states] == [("accepted_risk", "accepted_risk", WORDS)]


# 5. The boot repair and the loop's prompt ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_repair_applies_a_mobilize_accept_left_open_once(writes: list[dict[str, Any]]) -> None:
    case = _case("analyzing")
    answered_at = NOW - timedelta(days=2)
    events = [_gate(case, "waited", NOW - timedelta(days=3)), _gate(case, "answered", answered_at)]
    payload = {"answer": {"text": WORDS, "answered_at": answered_at.isoformat(), "answered_by": PERSON}}
    assert await answer._apply_missed_accept(cast(AsyncSession, _Session([], [payload])), case, events, now=NOW)
    assert case.state == "accepted_risk" and case.accepted_reason == WORDS
    assert writes[0]["actor"] == PERSON and writes[0]["actor_kind"] == "user"
    # Idempotent: the case is closed now, a second pass writes nothing.
    assert not await answer._apply_missed_accept(cast(AsyncSession, _Session([], [payload])), case, events, now=NOW)
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_the_repair_leaves_a_mobilize_approve_alone(writes: list[dict[str, Any]]) -> None:
    case = _case("analyzing")
    answered_at = NOW - timedelta(days=2)
    events = [_gate(case, "answered", answered_at, option="approve")]
    payload = {"answer": {"option": "approve", "label": "Approve", "answered_at": answered_at.isoformat()}}
    assert not await answer._apply_missed_accept(cast(AsyncSession, _Session([], [payload])), case, events, now=NOW)
    assert not writes and case.state == "analyzing"


def test_the_repair_version_is_bumped_for_6001() -> None:
    # #6279 bumped it again; the 6001 pass runs on every later version too.
    assert int(answer.UPGRADE_REPAIR_VERSION) >= 6001
    assert answer.UPGRADE_MARKER_KEY.endswith(f":{answer.UPGRADE_REPAIR_VERSION}")


def test_the_gate_answered_run_files_no_second_accept_card() -> None:
    prompt = builtin_agents._gate_answered_assignment({}, fleet_key="ctem-f2")["prompt"]
    assert "never file a card asking whether Accepted risk was set" in prompt
    assert "decision_item_id" in prompt
