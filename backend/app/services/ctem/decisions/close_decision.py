# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: who decided to close a case without its passing re-test, a person or the fleet's level (#6601).

A case with a validation plan resolves on a passing newest validation. Without one, the gate
``ctem.close_without_retest`` decides, and two things may answer it:

- a person: the newest answer they gave on the case's close (:func:`~app.services.ctem.cases.close_answers.newest_close_answer`). It is read from the
  decision item, never from the history's option key alone: "Test the untested techniques first" declines the
  close and holds until a newer answer or a passing re-test. Words typed with no option count only once the agent
  that read them passes the decision (``decision_item_id``, #6279).
- the autonomy level or the pin of the fleet that owns the case (:func:`level_close`), when no person's word is
  against it, no close card still waits and the newest validation did not fail. The platform computes it: the
  outcome an agent writes on the gate is never trusted.

An agent's ``not_relevant`` close that the scoping or a proven exposure holds is a person's to decide too
(:func:`~app.services.ctem.cases.close_answers.not_relevant_answer`, #6646), read from the same decisions.

Reads only: the caller (``update_ctem_case``, ``ctem_cases_store.update_case``) writes.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import close_answers


@dataclass(frozen=True)
class LevelClose:
    """Whether the fleet's level closes the case: ``refusal`` is empty when it does, ``by`` names what decided."""

    by: str = ""
    refusal: str = ""














def _why_not(answer: close_answers.CloseAnswer) -> str:
    """Why *answer* does not close the case (pure)."""
    if answer.verdict == close_answers.WORDS:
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
    newest = await close_answers.newest_close_answer(db, case)
    if newest is None or newest.verdict == close_answers.CLOSES or newest.item_id == str(item.id):
        return None
    given = await close_answers.read_decision(db, case, str(item.id))
    if given is not None and given.at > newest.at:
        return None
    return f"decision {item.id} was answered before: {_why_not(newest)}"








async def not_relevant_superseded(db: AsyncSession, case: Any, item: Any, history: Iterable[Any]) -> str | None:
    """Why the not-relevant close decided on *item* no longer holds: a newer answer declined it, else ``None``."""
    if await close_answers.read_decision(db, case, str(item.id), close_answers.reads_not_relevant) is None:
        return None
    closes, answer = await close_answers.not_relevant_answer(db, case, history=history, decision_item_id=item.id)
    if closes or answer is None:
        return None
    return f"decision {item.id} was answered before: {close_answers.why_not_relevant(answer)}"


async def level_close(
    db: AsyncSession,
    case: Any,
    *,
    history: Iterable[Any],
    gate_state: Callable[[], Awaitable[tuple[bool, str, str | None]]],
    order_checked: bool = False,
) -> LevelClose:
    """Whether the autonomy of the fleet that owns *case* closes it without its re-test, and why not.

    *gate_state* answers ``(waits, by, level)`` for the :data:`~app.services.ctem.cases.close_answers.GATE`, pins included; it waits when no fleet or
    no catalog resolves. Every condition is required: the case is past scoping with no open evidence request
    (#2798; *order_checked* when the caller's gate write already went through that check), no person declined the
    close, no close card still waits, the newest validation did not fail, and the gate does not wait.
    """
    from app.services.ctem.cases.gate_answers import gate_key
    from app.services.ctem.cases.open_gates import open_gate_item_keys
    from app.services.ctem.decisions.gate_order import (
        close_at_scoping_refusal,
        evidence_pending_refusal,
        pending_evidence_requests,
    )

    events = list(history)
    early = None
    if not order_checked:
        early = close_at_scoping_refusal(close_answers.GATE, case.state, {str(e.kind) for e in events}) or evidence_pending_refusal(
            close_answers.GATE, case.state, pending_evidence_requests(events)
        )
    if early:
        return LevelClose(refusal=early.removesuffix(" Nothing was changed.").rstrip("."))
    answer = await close_answers.newest_close_answer(db, case)
    if answer is not None and answer.verdict != close_answers.CLOSES:
        return LevelClose(refusal=_why_not(answer))
    if any((gate_key(key) or ("",))[0] == close_answers.GATE for key in await open_gate_item_keys(db, str(case.id))):
        return LevelClose(refusal=f"a {close_answers.GATE} decision of this case still waits for a person")
    if (rules.latest_validation(getattr(case, "validations", None)) or {}).get("result") == "failed":
        return LevelClose(
            refusal="the newest validation failed, so the exposure is still there: a person decides this close"
        )
    waits, by, _level = await gate_state()
    if waits:
        return LevelClose(refusal=f"{close_answers.GATE} waits for a person here ({by}): file its decision")
    return LevelClose(by=by)


__all__ = [
    "LevelClose",
    "level_close",
    "not_relevant_superseded",
    "superseded_refusal",
]
