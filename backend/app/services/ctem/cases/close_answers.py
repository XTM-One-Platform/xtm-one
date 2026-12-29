# SPDX-License-Identifier: Apache-2.0

"""What the answers to a close proposal say."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import cases as rules
from app.services.ctem.cases.open_gates import SCOPING_GATE
from app.services.ctem.core import clock

GATE = rules.CLOSE_WITHOUT_RETEST_GATE


#: What a person's answer says of the close.
CLOSES = "closes"


DECLINES = "declines"


#: Typed with no option: only the agent that read the words can say, by passing the decision.
WORDS = "words"


@dataclass(frozen=True)
class CloseAnswer:
    """One answer on the close of a case."""

    verdict: str
    at: datetime
    #: Read from the decision a person answered; ``False`` when only the history's option key is left.
    verified: bool
    #: The option as the person read it, or their words.
    said: str
    item_id: str | None = None
    #: The gate the decision was filed on, ``""`` when it was not read from one.
    gate: str = ""
    #: When the person gave an answer the platform applied later, after a re-check that changed nothing (#6580):
    #: *at* is then the time it was applied, on the facts of that re-check. ``None`` for any other answer.
    held_since: datetime | None = None

    @property
    def given_at(self) -> datetime:
        """When the person answered: what orders their answers."""
        return self.held_since or self.at


def _at(value: datetime | None) -> datetime:
    return clock.as_utc(value) or datetime.min.replace(tzinfo=UTC)


def _reads_close(gate: str, option: object, label: object) -> bool:
    return rules.chooses_close(option, label) or (gate == GATE and rules.approves_close(option, label))


def reads_not_relevant(gate: str, option: object, label: object) -> bool:
    """Whether the option chosen on a *gate* decision closes the case as not relevant (#6646, pure)."""
    if gate == SCOPING_GATE:
        return rules.approves_not_relevant(option, label)
    return _reads_close(gate, option, label)


async def read_decision(
    db: AsyncSession, case: Any, item_id: str, reads: Callable[[str, object, object], bool] = _reads_close
) -> CloseAnswer | None:
    """What a person answered on decision *item_id* of *case*, ``None`` when it is no person's applied answer.

    *reads* says whether the option is the close asked about.
    """
    from app.services.ctem.cases.decision_recheck import NOT_APPLIED_KEY
    from app.services.ctem.cases.gate_answers import NO_ANSWERED_CLOSE, person_answered_decision

    try:
        _person, item, decision, gate, option, label, words = await person_answered_decision(
            db, case, item_id, template=NO_ANSWERED_CLOSE
        )
    except rules.CaseRuleError:
        return None
    answered = (item.payload or {}).get("answer") or {}
    if answered.get(NOT_APPLIED_KEY):
        # Held for a joined signal (#5169): recorded, not a decision yet.
        return None
    verdict = WORDS if not option.strip() else CLOSES if reads(gate, option, label) else DECLINES
    said = " ".join(str(label or option or words or "").split())[:200]
    return CloseAnswer(verdict, _at(decision.answered_at), True, said, item_id, gate, _held_since(answered))


async def newest_close_answer(db: AsyncSession, case: Any) -> CloseAnswer | None:
    """The newest answer on the close of *case* without its re-test, ``None`` when nobody answered one.

    An answer on the close is any answer of the :data:`GATE` card, or the option ``close_not_exposed`` as the
    newest answer of another ``ctem.`` gate (#4636). The option is read with its label on the decision item the
    event names; an event that names none (written before #6055, or by a run) is read by its key. A close read
    from a key alone never lifts what a person's decision declined: only a decision they answered does.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.models.work_item import WorkItem
    from app.services.ctem.cases.open_gates import waited_item_keys

    rows = await db.scalars(
        select(CtemCaseEvent).where(
            CtemCaseEvent.case_id == case.id,
            CtemCaseEvent.kind == "gate",
            CtemCaseEvent.to_value == "answered",
            CtemCaseEvent.from_value.like("ctem.%"),
        )
    )
    events = [row for row in rows if row.to_value == "answered"]
    events.sort(key=lambda row: _at(getattr(row, "at", None)), reverse=True)
    answers: list[CloseAnswer] = []
    seen_items: set[str] = set()
    other_gates: set[str] = set()
    for row in events:
        gate = str(row.from_value or "")
        on_card = gate == GATE
        if not on_card:
            if gate in other_gates:
                continue
            other_gates.add(gate)
            if not rules.closes_on_word(row.evidence):
                continue
        item_id = str(getattr(row, "work_item_id", None) or "") or None
        read = await read_decision(db, case, item_id) if item_id else None
        if item_id:
            seen_items.add(item_id)
        at, option = _at(getattr(row, "at", None)), str(row.evidence or "").strip()
        if read is None:
            verdict = WORDS if not option else CLOSES if _reads_close(gate, option, None) else DECLINES
            answers.append(CloseAnswer(verdict, at, False, option, item_id))
        elif on_card:
            answers.append(CloseAnswer(read.verdict, at, True, read.said, item_id))
        elif read.verdict != DECLINES:
            # The option, or the words a run recorded as this option (CTEM_EXPOSURE_PROOF_RULE).
            answers.append(CloseAnswer(CLOSES, at, True, read.said, item_id))
    cards = await db.execute(
        select(WorkItem.id).where(WorkItem.correlation_key.in_(waited_item_keys(GATE, str(case.id))))
    )
    for card_id in cards.scalars():
        # A card filed with no wait on the history: its answer is the person's word all the same.
        if str(card_id) not in seen_items and (read := await read_decision(db, case, str(card_id))) is not None:
            answers.append(read)
    return _newest(answers)


def _newest(answers: Iterable[CloseAnswer]) -> CloseAnswer | None:
    """The answer that holds, newest first; at one instant the one that does not close (pure)."""
    ordered = sorted(answers, key=lambda a: (a.at, a.verdict != CLOSES), reverse=True)
    newest = ordered[0] if ordered else None
    if newest is not None and newest.verdict == CLOSES and not newest.verified:
        person = next((a for a in ordered if a.verified), None)
        if person is not None and person.verdict != CLOSES:
            return person
    return newest


def _held_since(said: dict[str, Any]) -> datetime | None:
    """When a person gave the answer *said* the platform applied after a re-check (#6580), else ``None`` (pure)."""
    from app.services.ctem.cases.decision_notes import APPLIED_AFTER_RECHECK_KEY

    if not said.get(APPLIED_AFTER_RECHECK_KEY):
        return None
    try:
        return clock.as_utc(datetime.fromisoformat(str(said.get("answered_at"))))
    except ValueError:
        return None


async def not_relevant_answer(
    db: AsyncSession, case: Any, *, history: Iterable[Any], decision_item_id: object = None
) -> tuple[bool, CloseAnswer | None]:
    """``(closes, answer)``: whether a person's decision closes *case* as not relevant, and the answer that says so.

    Read from the decisions alone (#6646): those the *history*'s ``answered`` gates name, every decision filed
    under a gate key of the case, and *decision_item_id*. An option closes as :func:`reads_not_relevant` reads it;
    words typed with no option close only through *decision_item_id*, passed by the agent that read them (#6279).
    The newest answer on the close holds: one that declined it on the ``ctem.scoping.not_relevant`` or the
    :data:`GATE` card, or a newer one of the same gate, ends an older close. An answer on another subject (a fix
    chosen, a ticket opened) neither closes nor declines; the newest is returned when nothing else was answered.
    """
    from app.models.work_item import WorkItem
    from app.services.ctem.cases.gate_keys import item_keys

    passed = str(decision_item_id or "").strip().lower()
    ids = [passed] if passed else []
    ids += [
        str(getattr(row, "work_item_id", None) or "").lower()
        for row in history
        if getattr(row, "kind", None) == "gate" and getattr(row, "to_value", None) == "answered"
    ]
    cards = await db.execute(select(WorkItem.id).where(WorkItem.correlation_key.in_(list(item_keys(str(case.id))))))
    ids += [str(card_id) for card_id in cards.scalars()]
    answers = [
        read
        for item_id in dict.fromkeys(i for i in ids if i)
        if (read := await read_decision(db, case, item_id, reads_not_relevant)) is not None
    ]
    # Newest first; at one instant the one that does not close.
    answers.sort(key=lambda a: (a.given_at, a.verdict != CLOSES), reverse=True)
    newer: dict[str, CloseAnswer] = {}
    for answer in answers:
        if answer.verdict == CLOSES or (answer.verdict == WORDS and answer.item_id == passed):
            return (False, newer[answer.gate]) if answer.gate in newer else (True, answer)
        if answer.gate in (SCOPING_GATE, GATE):
            return False, answer
        newer.setdefault(answer.gate, answer)
    named = next((a for a in answers if a.item_id == passed), None)
    return False, named or (answers[0] if answers else None)


def why_not_relevant(answer: CloseAnswer | None) -> str:
    """Why *answer* is no person's decision to close as not relevant (pure)."""
    if answer is None:
        return "no decision of this case answered by a person chose this close"
    named = f"decision {answer.item_id} ({answer.gate})"
    if answer.verdict == WORDS:
        return (
            f"a person answered {named} in their own words: read them, and only when they decide this close pass "
            "that decision as decision_item_id"
        )
    return f'a person answered {named} with "{answer.said or "another option"}", which is not this close'
