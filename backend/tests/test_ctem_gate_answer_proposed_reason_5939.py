# SPDX-License-Identifier: Apache-2.0

"""#5939: an accept on the ``ctem.accept_risk`` card records the reason the card proposed, never the option's effect.

Before, a person who answered the accept option with no typed text got the option's effect ("The case moves to
Accepted risk in your name with the reason above ...") recorded as ``accepted_reason`` and as the reason of the
``state`` event: the justification the card proposed in its context was lost. Now the typed words win, else the
card's proposed reason (the option's own ``reason``, else ``ask.context``), else the label as a last resort; the
effect never. The boot repair applies the same order to a missed accept and gives an accepted case recorded
with the effect or the label back its proposed reason, once.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services import work_item as work_item_service
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as ctem_cases_store
from app.services.ctem.cases import open_gates
from app.services.ctem.decisions import gate_answer as answer
from app.services.work_item import accepts_as_person, accepts_risk_option

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
GATE = answer.ACCEPT_RISK_GATE
PROPOSED = "The portal is internal only and a WAF rule blocks the exploit path."
ACCEPT = {
    "key": "accept_90d",
    "label": "Accept the risk with a review in 90 days",
    "effect": (
        "The case moves to Accepted risk in your name with the reason above and a review date in 90 days. "
        "It no longer counts as overdue. You can reopen it at any time."
    ),
}
DECLINE = {"key": "decline", "label": "Do not accept: keep the case open"}
ASK = {"question": "Accept the exposure of portal?", "context": PROPOSED, "options": [ACCEPT, DECLINE]}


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
    return CtemCase(id=uuid.uuid4(), title="Accept the exposure of portal", state=state)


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


async def _answer(*, text: str | None, from_card: bool) -> tuple[CtemCase, _Session]:
    """The accept as ``answer_work_item`` gives it: the web card (*from_card*) or any channel."""
    case = _case()
    db = _Session(case, [_gate(case, "waited", NOW - timedelta(hours=1))])
    item = SimpleNamespace(correlation_key=f"ctem:accept-risk:{case.id}", status="open", result=None)
    assert accepts_as_person(item.correlation_key, from_card=from_card, by_person=True)
    assert accepts_risk_option(item.correlation_key, ACCEPT)
    reason, until = answer.option_acceptance(
        GATE,
        ACCEPT,
        text=text,
        accepted_until=None,
        now=NOW,
        carried=not from_card,
        proposed=answer.proposed_reason(GATE, ASK, ACCEPT),
    )
    await answer.apply_answer(
        cast(AsyncSession, db),
        item,
        option=ACCEPT["key"],
        label=ACCEPT["label"],
        by=PERSON,
        now=NOW,
        reason=reason,
        accepted_until=until,
        from_card=True,
        text=text,
    )
    return case, db


def _state_reasons(db: _Session) -> list[str | None]:
    return [r.reason for r in db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]


def test_the_proposed_reason_is_the_options_own_reason_else_the_cards_context() -> None:
    assert answer.proposed_reason(GATE, ASK, ACCEPT) == PROPOSED
    assert answer.proposed_reason(GATE, ASK, {**ACCEPT, "reason": " Own reason "}) == "Own reason"
    assert answer.proposed_reason(GATE, {"context": "  "}, ACCEPT) is None
    assert answer.proposed_reason(GATE, None, None) is None
    # The remediation card asks its own reason: its context is never a proposed reason.
    assert answer.proposed_reason(answer.REMEDIATION_GATE, ASK, ACCEPT) is None


@pytest.mark.parametrize("from_card", [True, False], ids=["web card", "channel"])
@pytest.mark.asyncio
async def test_an_accept_with_no_text_records_the_proposed_reason(
    writes: list[dict[str, Any]], from_card: bool
) -> None:
    case, db = await _answer(text=None, from_card=from_card)
    assert case.state == "accepted_risk"
    assert case.accepted_reason == PROPOSED
    assert _state_reasons(db) == [PROPOSED]
    assert ACCEPT["effect"] not in (case.accepted_reason or "")


@pytest.mark.parametrize("from_card", [True, False], ids=["web card", "channel"])
@pytest.mark.asyncio
async def test_typed_words_win_over_the_proposed_reason(writes: list[dict[str, Any]], from_card: bool) -> None:
    case, db = await _answer(text="  Compensating control in place  ", from_card=from_card)
    assert case.accepted_reason == "Compensating control in place"
    assert _state_reasons(db) == ["Compensating control in place"]


def test_the_effect_is_never_the_reason() -> None:
    reason, _ = answer.option_acceptance(GATE, ACCEPT, text=None, accepted_until=None, now=NOW, carried=True)
    assert reason == ACCEPT["label"] and reason != ACCEPT["effect"]
    only_effect = {"key": "accept", "effect": ACCEPT["effect"]}
    assert answer.option_acceptance(GATE, only_effect, text=None, accepted_until=None, now=NOW)[0] is None


def test_answer_work_item_passes_the_cards_proposed_reason() -> None:
    # The web and channel answers go through answer_work_item: it reads the card's proposed reason.
    source = inspect.getsource(work_item_service)
    assert "proposed=proposed_reason(accept_gate, ask, chosen)" in source


@pytest.mark.asyncio
async def test_the_boot_repair_applies_a_missed_accept_with_the_proposed_reason(writes: list[dict[str, Any]]) -> None:
    case = _case("analyzing")
    answered_at = NOW - timedelta(days=2)
    events = [_gate(case, "waited", NOW - timedelta(days=3)), _gate(case, "answered", answered_at, option="accept_90d")]
    payload = {"answer": {"option": "accept_90d", "label": ACCEPT["label"], "answered_at": answered_at.isoformat()}}
    db = _Session([], [payload], [(ASK, None)])
    assert await answer._apply_missed_accept(cast(AsyncSession, db), case, events, now=NOW)
    assert case.state == "accepted_risk" and case.accepted_reason == PROPOSED
    assert writes[0]["reason"] == PROPOSED


@pytest.mark.parametrize("recorded", [ACCEPT["effect"], ACCEPT["label"]], ids=["effect", "label"])
@pytest.mark.asyncio
async def test_the_boot_repair_restores_the_proposed_reason_once(recorded: str) -> None:
    case = _case("accepted_risk")
    case.accepted_reason = recorded
    events = [_gate(case, "answered", NOW - timedelta(days=1), option="accept_90d")]
    db = _Session([(ASK, None)])
    assert await answer._correct_accepted_reason(cast(AsyncSession, db), case, events, now=NOW)
    assert case.accepted_reason == PROPOSED
    [note] = [r for r in db.added if isinstance(r, CtemCaseEvent)]
    assert note.kind == "note" and PROPOSED in (note.reason or "")
    # Idempotent: the second boot finds the proposed reason and writes nothing.
    again = _Session([(ASK, None)])
    assert not await answer._correct_accepted_reason(cast(AsyncSession, again), case, events, now=NOW)
    assert again.added == []


@pytest.mark.asyncio
async def test_the_boot_repair_keeps_a_reason_the_person_typed() -> None:
    case = _case("accepted_risk")
    case.accepted_reason = "Compensating control in place"
    events = [_gate(case, "answered", NOW - timedelta(days=1), option="accept_90d")]
    db = _Session([(ASK, None)])
    assert not await answer._correct_accepted_reason(cast(AsyncSession, db), case, events, now=NOW)
    assert case.accepted_reason == "Compensating control in place" and db.added == []


@pytest.mark.asyncio
async def test_the_boot_repair_leaves_a_card_with_no_proposed_reason() -> None:
    case = _case("accepted_risk")
    case.accepted_reason = ACCEPT["effect"]
    events = [_gate(case, "answered", NOW - timedelta(days=1), option="accept_90d")]
    db = _Session([({"question": "Accept?", "options": [ACCEPT]}, None)])
    assert not await answer._correct_accepted_reason(cast(AsyncSession, db), case, events, now=NOW)
    assert case.accepted_reason == ACCEPT["effect"] and db.added == []
