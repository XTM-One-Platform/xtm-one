# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: who decided to close a case without its passing re-test, a person or the fleet's level (#6601).

A case with a validation plan resolves on a passing newest validation. Without one, the gate
``ctem.close_without_retest`` decides, and two things may answer it:

- a person: the newest answer they gave on the case's close (:func:`newest_close_answer`). It is read from the
  decision item, never from the history's option key alone: "Test the untested techniques first" declines the
  close and holds until a newer answer or a passing re-test. Words typed with no option count only once the agent
  that read them passes the decision (``decision_item_id``, #6279).
- the autonomy level or the pin of the fleet that owns the case (:func:`level_close`), when no person's word is
  against it, no close card still waits and the newest validation did not fail. The platform computes it: the
  outcome an agent writes on the gate is never trusted.

Reads only: the caller (``update_ctem_case``, ``ctem_cases_store.update_case``) writes.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import ctem_cases as rules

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


@dataclass(frozen=True)
class LevelClose:
    """Whether the fleet's level closes the case: ``refusal`` is empty when it does, ``by`` names what decided."""

    by: str = ""
    refusal: str = ""


def _at(value: datetime | None) -> datetime:
    return rules.as_utc(value) or datetime.min.replace(tzinfo=UTC)


def _reads_close(gate: str, option: object, label: object) -> bool:
    return rules.chooses_close(option, label) or (gate == GATE and rules.approves_close(option, label))


async def _read_decision(db: AsyncSession, case: Any, item_id: str) -> CloseAnswer | None:
    """What a person answered on decision *item_id* of *case*, ``None`` when it is no person's applied answer."""
    from app.services.ctem_decision_retarget import NOT_APPLIED_KEY
    from app.services.ctem_gate_answer import NO_ANSWERED_CLOSE, person_answered_decision

    try:
        _person, item, decision, gate, option, label, words = await person_answered_decision(
            db, case, item_id, template=NO_ANSWERED_CLOSE
        )
    except rules.CaseRuleError:
        return None
    if ((item.payload or {}).get("answer") or {}).get(NOT_APPLIED_KEY):
        # Held for a joined signal (#5169): recorded, not a decision yet.
        return None
    verdict = WORDS if not option.strip() else CLOSES if _reads_close(gate, option, label) else DECLINES
    said = " ".join(str(label or option or words or "").split())[:200]
    return CloseAnswer(verdict, _at(decision.answered_at), True, said, item_id)


async def newest_close_answer(db: AsyncSession, case: Any) -> CloseAnswer | None:
    """The newest answer on the close of *case* without its re-test, ``None`` when nobody answered one.

    An answer on the close is any answer of the :data:`GATE` card, or the option ``close_not_exposed`` as the
    newest answer of another ``ctem.`` gate (#4636). The option is read with its label on the decision item the
    event names; an event that names none (written before #6055, or by a run) is read by its key. A close read
    from a key alone never lifts what a person's decision declined: only a decision they answered does.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.models.work_item import WorkItem
    from app.services.ctem_gate_order import waited_item_keys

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
        read = await _read_decision(db, case, item_id) if item_id else None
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
        if str(card_id) not in seen_items and (read := await _read_decision(db, case, str(card_id))) is not None:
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


def _why_not(answer: CloseAnswer) -> str:
    """Why *answer* does not close the case (pure)."""
    if answer.verdict == WORDS:
        named = f"decision {answer.item_id}" if answer.item_id else "the decision"
        return (
            f"a person answered {named} on this close in their own words: read them, and only when they decide the "
            "close pass that decision as decision_item_id"
        )
    return (
        f'a person answered this close with "{answer.said or "another option"}", which is not the close: it holds '
        "until a person chooses the close or the re-test passes"
    )


async def superseded_refusal(db: AsyncSession, case: Any, item: Any) -> str | None:
    """Why the close decided on *item* no longer holds: a newer answer on the close declined it, else ``None``."""
    newest = await newest_close_answer(db, case)
    if newest is None or newest.verdict == CLOSES or newest.item_id == str(item.id):
        return None
    given = await _read_decision(db, case, str(item.id))
    if given is not None and given.at > newest.at:
        return None
    return f"decision {item.id} was answered before: {_why_not(newest)}"


async def level_close(
    db: AsyncSession,
    case: Any,
    *,
    history: Iterable[Any],
    gate_state: Callable[[], Awaitable[tuple[bool, str, str | None]]],
    order_checked: bool = False,
) -> LevelClose:
    """Whether the autonomy of the fleet that owns *case* closes it without its re-test, and why not.

    *gate_state* answers ``(waits, by, level)`` for the :data:`GATE`, pins included; it waits when no fleet or
    no catalog resolves. Every condition is required: the case is past scoping with no open evidence request
    (#2798; *order_checked* when the caller's gate write already went through that check), no person declined the
    close, no close card still waits, the newest validation did not fail, and the gate does not wait.
    """
    from app.services.ctem_gate_answer import gate_key
    from app.services.ctem_gate_order import (
        close_at_scoping_refusal,
        evidence_pending_refusal,
        open_gate_item_keys,
        pending_evidence_requests,
    )

    events = list(history)
    early = None
    if not order_checked:
        early = close_at_scoping_refusal(GATE, case.state, {str(e.kind) for e in events}) or evidence_pending_refusal(
            GATE, case.state, pending_evidence_requests(events)
        )
    if early:
        return LevelClose(refusal=early.removesuffix(" Nothing was changed.").rstrip("."))
    answer = await newest_close_answer(db, case)
    if answer is not None and answer.verdict != CLOSES:
        return LevelClose(refusal=_why_not(answer))
    if any((gate_key(key) or ("",))[0] == GATE for key in await open_gate_item_keys(db, str(case.id))):
        return LevelClose(refusal=f"a {GATE} decision of this case still waits for a person")
    if (rules.latest_validation(getattr(case, "validations", None)) or {}).get("result") == "failed":
        return LevelClose(
            refusal="the newest validation failed, so the exposure is still there: a person decides this close"
        )
    waits, by, _level = await gate_state()
    if waits:
        return LevelClose(refusal=f"{GATE} waits for a person here ({by}): file its decision")
    return LevelClose(by=by)


__all__ = [
    "CLOSES",
    "DECLINES",
    "GATE",
    "WORDS",
    "CloseAnswer",
    "LevelClose",
    "level_close",
    "newest_close_answer",
    "superseded_refusal",
]
