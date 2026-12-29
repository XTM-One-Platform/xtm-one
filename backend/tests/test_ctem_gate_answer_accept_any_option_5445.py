# SPDX-License-Identifier: Apache-2.0

"""#5445, #6752: on the ``ctem.accept_risk`` gate the option that carries ``accepted_until`` accepts the risk.

Before, an option such as ``set_now`` ("Set it now") was read as an accept only when its key or label
said "accept", and only from the web card: the case moved ``waiting_decision`` -> ``analyzing``
(``GATE_NEXT["ctem.accept_risk"]`` is ``None``, turned into ``analyzing`` by a fallback) and the
person's acceptance was lost. #5445 made every option of that gate but a decline, a park or a close the accept,
"Patch now" included; since #6752 the card says which one accepts, and only the words of a card filed before
that are read. It accepts on every channel that records the answer as a person; a gate whose next step is none never moves the
case by code; the boot repair applies the accepts answered before the fix.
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
from app.services import ctem_cases as rules
from app.services import ctem_cases_store, ctem_gate_order
from app.services import ctem_gate_answer as answer
from app.services.work_item import accepts_as_person, accepts_risk_option, answered_as_person

NOW = datetime(2026, 12, 14, 11, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = answer.ACCEPT_RISK_GATE
SET_NOW = {"key": "set_now", "label": "Set it now"}
DECLINE = {"key": "decline", "label": "Do not accept: keep the case open"}
#: Options the gate recorded as an acceptance until #6752.
NOT_ACCEPTS = [
    ("B", "Patch now"),
    ("patch", "Patch now"),
    ("fix", "Fix it instead"),
    ("ask_owner", "Ask the owner"),
    ("B", "Close once patched"),
    ("close_retired", None),
    ("close_not_relevant", "Close as not relevant"),
]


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

    monkeypatch.setattr(ctem_gate_order, "open_gate_item_keys", _none)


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
    return CtemCase(id=uuid.uuid4(), title="Accept the exposure of portal", state=state)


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


async def _answer(option: dict[str, Any], *, by: str = PERSON, from_card: bool = False) -> tuple[CtemCase, Any, Any]:
    """The answer as ``answer_work_item`` gives it, on any channel."""
    case = _case()
    db = _Session(case, [_gate(case, "waited", NOW - timedelta(hours=1))])
    item = SimpleNamespace(correlation_key=f"ctem:accept-risk:{case.id}", status="open", result=None)
    accepting = accepts_as_person(
        item.correlation_key, from_card=from_card, by_person=by == PERSON
    ) and accepts_risk_option(item.correlation_key, option)
    reason, until = answer.option_acceptance(GATE, option, text=None, accepted_until=None, now=NOW)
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


@pytest.mark.parametrize(
    ("key", "label", "accepts"),
    [
        ("set_now", "Set it now", True),
        ("accept_90d", "Accept the risk with a review in 90 days", True),
        ("approve", None, True),
        ("decline", "Do not accept", False),
        ("park", None, False),
        ("later", None, False),
        ("keep_open", "Keep the case open", False),
        ("no", None, False),
        ("reject_and_close", None, False),
        ("close_not_exposed", None, False),
        ("other", "Do not accept: keep it open", False),
        ("", None, False),
        # #6752: a close is no accept, whatever its key, read with the label the person saw.
        ("close_not_relevant", None, False),
        ("close_not_relevant", "Close as not relevant", False),
        ("dismiss", "Dismiss the case", False),
        ("B", "Close as not relevant now", False),
        ("B", "Close the case", False),
        ("B", "Close as not relevant, no risk accepted", False),
        ("B", "Close without accepting the risk", False),
        ("close_without_accepting", None, False),
        ("B", "Close the case instead of accepting the risk", False),
        ("accept", "Close as not relevant", False),
        # A close by accepting is the accept.
        ("accept", "Accept the risk and close the case", True),
        ("B", "Close as accepted risk", True),
        ("close_accepted_risk", "Close as accepted risk", True),
        ("close_accepted_risk", None, True),
        ("B", "Close the case and accept the risk", True),
        ("B", "Close the case as an accepted risk", True),
        ("B", "Close it: accept the risk for 90 days", True),
        ("B", "Close the case - accept the risk", True),
    ],
)
def test_the_words_of_a_card_filed_before_6752_say_what_accepts(key: str, label: str | None, accepts: bool) -> None:
    card = {"options": [{"key": key, "label": label}, DECLINE]}
    assert answer.accepts_on_gate(GATE, key, label, ask=card) is accepts
    assert answer.accepts_on_gate(GATE, key, label) is accepts


@pytest.mark.parametrize(("key", "label"), NOT_ACCEPTS)
@pytest.mark.parametrize("filed_before", [True, False])
def test_an_option_that_is_not_the_accept_accepts_nothing(key: str, label: str | None, filed_before: bool) -> None:
    accept = {"key": "accept", "label": "Accept the risk", **({} if filed_before else {"accepted_until": "2027-03-31"})}
    card = {"options": [accept, {"key": key, "label": label}]}
    assert not answer.accepts_on_gate(GATE, key, label, ask=card)
    assert answer.accepts_on_gate(GATE, "accept", "Accept the risk", ask=card)


@pytest.mark.parametrize("until", ["2027-03-31", answer.NO_END_DATE])
@pytest.mark.parametrize(
    ("key", "label"), [("A", "Until the end of March"), ("set_now", "Set it now"), ("wait", "Wait")]
)
def test_the_option_that_carries_accepted_until_accepts_whatever_its_name(key: str, label: str, until: str) -> None:
    card = {"options": [{"key": key, "label": label, "accepted_until": until}, {"key": "B", "label": "Accept it all"}]}
    assert answer.accepts_on_gate(GATE, key.upper(), label, ask=card)
    assert not answer.accepts_on_gate(GATE, "B", "Accept it all", ask=card), "the card says which one accepts"
    assert not answer.accepts_on_gate(GATE, "unknown", None, ask=card)


@pytest.mark.parametrize(
    ("options", "problem"),
    [
        ([{"key": "accept", "label": "Accept the risk"}, DECLINE], "set accepted_until on it"),
        ([], "set accepted_until on it"),
        ([{"key": "accept", "label": "Accept", "accepted_until": "2026-12-13"}, DECLINE], "has passed"),
        ([{"key": "B", "label": "Close as not relevant", "accepted_until": "2027-03-31"}], "a refusal or a close"),
        ([{**DECLINE, "accepted_until": "none"}], "a refusal or a close"),
        ([{"key": "accept", "label": "Accept", "accepted_until": "2026-12-14"}, DECLINE], None),
        ([{"key": "A", "label": "Keep the risk accepted", "accepted_until": "none"}, DECLINE], None),
        ([{"key": "A", "label": "Close as accepted risk", "accepted_until": "2027-03-31"}, DECLINE], None),
    ],
)
def test_a_card_that_does_not_say_what_accepts_is_refused(options: list[dict[str, Any]], problem: str | None) -> None:
    said = answer.accept_card_problem(f"ctem:accept-risk:{uuid.UUID(PERSON)}", {"options": options}, now=NOW)
    assert (said is None) if problem is None else (said is not None and problem in said)


@pytest.mark.parametrize(
    ("options", "problem"),
    [
        ([{"key": "accept", "label": "Accept the risk"}, DECLINE], None),
        ([{"key": "accept", "label": "Accept", "accepted_until": "2026-12-14"}, DECLINE], None),
        ([{"key": "accept", "label": "Accept", "accepted_until": "2026-12-13"}, DECLINE], "has passed"),
        ([{"key": "B", "label": "Close as not relevant", "accepted_until": "2027-03-31"}], "does not accept the risk"),
        ([{**DECLINE, "accepted_until": "none"}], "does not accept the risk"),
    ],
)
def test_the_end_date_of_another_gate_s_card_is_checked_too(options: list[dict[str, Any]], problem: str | None) -> None:
    """#7270: optional there, but never passed, nor on an option that would store it nowhere."""
    said = answer.accept_card_problem(f"ctem:remediation:{uuid.UUID(PERSON)}", {"options": options}, now=NOW)
    assert (said is None) if problem is None else (said is not None and problem in said)


def test_the_write_of_an_agent_is_refused_with_what_to_add() -> None:
    from app.services.ctem_card_quality import refuse_low_quality

    key = f"ctem:accept-risk:{uuid.UUID(PERSON)}"
    accept = {"key": "accept", "label": "Accept the risk", "effect": "The case closes until the end date."}
    card = {
        "question": "Accept the exposure of the portal?",
        "context": "The portal runs an old release and no fix exists yet.",
        "options": [accept, {**DECLINE, "effect": "The case stays open and the patch is planned."}],
        "recommendation": "accept",
    }
    with pytest.raises(ValueError, match=re.escape(answer.ACCEPT_CARD_NEEDS_DATE)):
        refuse_low_quality(key, card)
    refuse_low_quality(key, {**card, "options": [{**accept, "accepted_until": "none"}, card["options"][1]]})


def test_other_gates_still_need_the_option_to_say_accept() -> None:
    assert not answer.accepts_on_gate(answer.REMEDIATION_GATE, "set_now", "Set it now")
    assert answer.accepts_on_gate(answer.REMEDIATION_GATE, "accept_risk", None)
    case_id = uuid.uuid4()
    assert not accepts_risk_option(f"ctem:remediation:{case_id}", SET_NOW)
    assert accepts_risk_option(f"ctem:accept-risk:{case_id}", SET_NOW)


def test_any_channel_answering_as_a_person_accepts_on_the_accept_gate_only() -> None:
    case_id = uuid.uuid4()
    gate_key = f"ctem:accept-risk:{case_id}"
    assert accepts_as_person(gate_key, from_card=False, by_person=True)
    assert not accepts_as_person(gate_key, from_card=False, by_person=False)
    # Since #5483 the remediation decision accepts as the person on every channel too.
    assert accepts_as_person(f"ctem:remediation:{case_id}", from_card=False, by_person=True)
    assert not accepts_as_person(f"ctem:remediation:{case_id}", from_card=False, by_person=False)
    assert not accepts_as_person(f"ctem:mobilize:{case_id}", from_card=False, by_person=True)
    assert accepts_as_person(f"ctem:remediation:{case_id}", from_card=True, by_person=True)


def test_a_delegated_agent_answering_for_the_person_is_not_the_person() -> None:
    # decision_router.answer_decision gives a delegate the person's user id with acting_as set.
    uid = uuid.UUID(PERSON)
    assert answered_as_person(uid, None)
    assert answered_as_person(uid, "  ")
    assert not answered_as_person(uid, "agent:delegate")
    assert not answered_as_person(None, None)
    gate_key = f"ctem:accept-risk:{uuid.uuid4()}"
    by_person = answered_as_person(uid, "agent:delegate")
    assert not (
        accepts_as_person(gate_key, from_card=False, by_person=by_person) and accepts_risk_option(gate_key, SET_NOW)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("from_card", [True, False])
async def test_set_now_accepts_the_risk_as_the_person(writes: list[dict[str, Any]], from_card: bool) -> None:
    case, db, item = await _answer(SET_NOW, from_card=from_card)
    assert case.state == "accepted_risk"
    assert case.accepted_reason == "Set it now"
    assert case.accepted_until == datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE
    assert writes[0]["actor_kind"] == "user" and writes[0]["actor"] == PERSON
    states = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert [(s.from_value, s.to_value) for s in states] == [("waiting_decision", "accepted_risk")]
    assert item.status == "done"


@pytest.mark.asyncio
async def test_an_agent_never_accepts_the_risk(writes: list[dict[str, Any]]) -> None:
    # Through the card path an agent's accept is refused; on any other channel it is not an accept at all.
    case = _case()
    db = _Session(case, [_gate(case, "waited", NOW - timedelta(hours=1))])
    item = SimpleNamespace(correlation_key=f"ctem:accept-risk:{case.id}", status="open", result=None)
    reason, until = answer.option_acceptance(GATE, SET_NOW, text=None, accepted_until=None, now=NOW)
    with pytest.raises(rules.CaseRuleError, match=re.escape(answer.ACCEPT_NEEDS_PERSON)):
        await answer.apply_answer(
            cast(AsyncSession, db),
            item,
            option="set_now",
            label="Set it now",
            by="agent:triage",
            now=NOW,
            reason=reason,
            accepted_until=until,
            from_card=True,
        )
    assert not writes and case.state == "waiting_decision"
    case2, db2, _ = await _answer(SET_NOW, by="agent:triage")
    assert not writes and case2.state == "waiting_decision"
    assert not [r for r in db2.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]


@pytest.mark.asyncio
async def test_a_decline_pairs_the_wait_and_never_starts_an_analysis(writes: list[dict[str, Any]]) -> None:
    case, db, item = await _answer(DECLINE, from_card=True)
    assert case.state == "waiting_decision" and not writes and item.status == "open"
    gates = [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert gates and gates[-1].to_value == "answered"
    assert not [r for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]


@pytest.mark.asyncio
async def test_the_boot_repair_applies_a_missed_accept_once(writes: list[dict[str, Any]]) -> None:
    # Before the fix: answered set_now by the person, the case moved to analyzing.
    case = _case("analyzing")
    answered_at = NOW - timedelta(days=2)
    events = [
        _gate(case, "waited", NOW - timedelta(days=3)),
        _gate(case, "answered", answered_at, option="set_now"),
    ]
    moved = CtemCaseEvent(
        case_id=case.id, actor=PERSON, kind="state", from_value="waiting_decision", to_value="analyzing", at=answered_at
    )
    payload = {"answer": {"option": "set_now", "label": "Set it now", "answered_at": answered_at.isoformat()}}
    db = _Session([moved], [payload])
    assert await answer._apply_missed_accept(cast(AsyncSession, db), case, events, now=NOW)
    assert case.state == "accepted_risk" and case.accepted_reason == "Set it now"
    assert case.accepted_until == datetime(2026, 12, 12, 23, 59, 59, tzinfo=UTC) + rules.DEFAULT_MAX_ACCEPTANCE
    assert writes[0]["actor"] == PERSON and writes[0]["actor_kind"] == "user"
    # Idempotent: a second boot finds the case closed.
    assert not await answer._apply_missed_accept(cast(AsyncSession, _Session([], [])), case, events, now=NOW)
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_the_boot_repair_leaves_declines_agents_and_later_closes(writes: list[dict[str, Any]]) -> None:
    answered_at = NOW - timedelta(days=2)
    declined = _case("analyzing")
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([], [])),
        declined,
        [_gate(declined, "answered", answered_at, option="decline")],
        now=NOW,
    )
    by_agent = _case("analyzing")
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([], [])),
        by_agent,
        [_gate(by_agent, "answered", answered_at, by="agent:triage", option="set_now")],
        now=NOW,
    )
    delegated = _case("analyzing")
    delegated_payload = {
        "answer": {
            "option": "set_now",
            "label": "Set it now",
            "answered_at": answered_at.isoformat(),
            "answered_by": PERSON,
            "actor": "agent:delegate",
        }
    }
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([], [delegated_payload])),
        delegated,
        [_gate(delegated, "answered", answered_at, option="set_now")],
        now=NOW,
    )
    reopened = _case("analyzing")
    closed_since = CtemCaseEvent(
        case_id=reopened.id, actor=PERSON, kind="state", from_value="analyzing", to_value="resolved", at=NOW
    )
    assert not await answer._apply_missed_accept(
        cast(AsyncSession, _Session([closed_since], [])),
        reopened,
        [_gate(reopened, "answered", answered_at, option="set_now")],
        now=NOW,
    )
    assert not writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option", "label"),
    [("close_not_relevant", None), ("close_not_relevant", "Close as not relevant"), ("B", "Close as not relevant now")],
)
@pytest.mark.parametrize("on_answer", [True, False])
async def test_the_boot_repair_never_turns_a_close_into_an_accept(
    writes: list[dict[str, Any]], option: str, label: str | None, on_answer: bool
) -> None:
    # #6752: the label is read on the stored answer, else on the card the person answered.
    case = _case("analyzing")
    answered_at = NOW - timedelta(days=2)
    said = {"option": option, "answered_at": answered_at.isoformat(), **({"label": label} if on_answer else {})}
    card = {"options": [{"key": "accept", "label": "Accept the risk"}, {"key": option, "label": label}]}
    db = _Session([], [{"answer": said}], [(card, None)])
    events = [_gate(case, "answered", answered_at, option=option)]
    assert not await answer._apply_missed_accept(cast(AsyncSession, db), case, events, now=NOW)
    assert not writes and case.state == "analyzing"


def test_the_repair_version_is_bumped() -> None:
    # At least this rule's version, so a later bump does not break the test.
    assert int(answer.UPGRADE_REPAIR_VERSION) >= 5445
    assert answer.UPGRADE_MARKER_KEY.endswith(f":{answer.UPGRADE_REPAIR_VERSION}")


@pytest.mark.asyncio
async def test_the_boot_repair_reads_the_card_the_person_answered(writes: list[dict[str, Any]]) -> None:
    # #6752: the same key on a later card is another option; the option the person read decides.
    case = _case("analyzing")
    answered_at = NOW - timedelta(days=2)
    events = [_gate(case, "answered", answered_at, option="B")]
    later = {"options": [{"key": "B", "label": "Accept until March", "accepted_until": "2027-03-31"}]}
    said = {"option": "B", "label": "Patch now", "answered_at": answered_at.isoformat()}
    db = _Session([], [{"answer": said}], [(later, None)])
    assert not await answer._apply_missed_accept(cast(AsyncSession, db), case, events, now=NOW)
    assert not writes
    db = _Session([], [{"answer": {**said, "label": "Accept until March"}}], [(later, None)])
    assert await answer._apply_missed_accept(cast(AsyncSession, db), case, events, now=NOW)
    assert case.accepted_until == datetime(2027, 3, 31, 23, 59, 59, tzinfo=UTC)
