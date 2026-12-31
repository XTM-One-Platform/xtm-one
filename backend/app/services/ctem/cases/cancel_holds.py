# SPDX-License-Identifier: Apache-2.0

"""Whose cancel a cancelled remediation decision carries, and whether it holds (#4312, #7462).

A person's cancel holds: the decision is not filed again until the case's facts change. A card its own agent
withdrew before anyone answered is no person's word: it never blocks the corrected card, and the case it leaves
with no decision waits on nobody.

:func:`persons_cancel` is the one rule. ``risk_facts.held_decision`` (the filing) and
``case_stall._cancel_holds`` (the stall sweep) both read it. The marks are the platform's alone, written at the
cancel by ``decisions/card_withdrawal.py``; a cancel with no mark (written before #7462, or by a path that does
not know who cancelled) holds.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, or_

from app.services.ctem.cases import agent_decisions

#: The payload key saying who cancelled the decision: one of the three values below.
CANCELLED_BY_KEY = "_cancelled_by"
#: A person cancelled it.
PERSON = "person"
#: An agent cancelled it and a person may have asked for it: it holds as a person's.
AGENT = "agent"
#: The agent withdrew it unanswered, in a run where nobody could have spoken about it: it never holds.
AGENT_WITHDREW = "agent_withdrew"

#: The payload key of the times the item was withdrawn that way (ISO 8601): one item can be reopened and withdrawn again.
WITHDRAWN_AT_KEY = "_withdrawn_at"
#: The payload key of the last time a person's words were written on an item of a case.
SPOKEN_AT_KEY = "_person_spoke_at"
_MARKS = (CANCELLED_BY_KEY, WITHDRAWN_AT_KEY, SPOKEN_AT_KEY)


def persons_cancel() -> ColumnElement[bool]:
    """SQL, on a cancelled ``WorkItem``: whether its cancel counts as a person's. The one rule of both readers."""
    from app.models.work_item import WorkItem
    from app.services.work_item_case_decision_fold import PLATFORM_CANCEL_KEY

    by = WorkItem.payload[CANCELLED_BY_KEY].as_string()
    return and_(
        # A cancel the platform wrote (#4388) is never a person's.
        WorkItem.payload[PLATFORM_CANCEL_KEY].as_string().is_(None),
        # Nor the cancel of a decision the re-scope asked to refile (#4391, #4435).
        WorkItem.payload[agent_decisions.FLAG_KEY].as_string().is_(None),
        # Nor a card its agent withdrew before anyone answered (#7462).
        or_(by.is_(None), by != AGENT_WITHDREW),
    )


def carry_marks(payload: Any, previous: Any = None) -> Any:
    """*payload*, written by anyone, with the marks *previous* stored and no other (pure)."""
    if not isinstance(payload, Mapping):
        return payload
    held = previous if isinstance(previous, Mapping) else {}
    return {**{k: v for k, v in payload.items() if k not in _MARKS}, **{k: held[k] for k in _MARKS if k in held}}


def refusal(case_id: object, status: str, at: datetime, cancelled_by: str | None, item_id: object) -> str:
    """What the agent reads when the decision it files again is held: who ended the last one, and the way out (pure)."""
    since = (
        "nothing about the case changed since (no new validation result, signal or member, no case merged in, no "
        "change applied, no risk recorded at a new scenario or stage, no reopen)"
    )
    head = f"Refused: the remediation decision of case {case_id} was {status} on {at.isoformat()} and {since}: "
    if status != "cancelled" or cancelled_by == PERSON:
        what = "cancel" if status == "cancelled" else "answer"
        return (
            f"{head}a person's {what} holds. Write a note on the case instead; file it again only once its facts "
            "change. Nothing was changed."
        )
    who = (
        "an agent cancelled it, and a person may have asked for that, so it holds as a person's cancel"
        if cancelled_by == AGENT
        else "who cancelled it is not recorded, so it holds as a person's cancel"
    )
    return (
        f"{head}{who}. If a person asked for it, write a note on the case and wait for its facts to change. If the "
        f"card was only withdrawn to be corrected, reopen work item {item_id} with update_work_item: status open, "
        "needs_human true and the corrected ask. Nothing was changed."
    )


__all__ = [
    "AGENT",
    "AGENT_WITHDREW",
    "CANCELLED_BY_KEY",
    "PERSON",
    "SPOKEN_AT_KEY",
    "WITHDRAWN_AT_KEY",
    "carry_marks",
    "persons_cancel",
    "refusal",
]
