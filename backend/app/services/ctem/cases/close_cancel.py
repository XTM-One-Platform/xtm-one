# SPDX-License-Identifier: Apache-2.0

"""Cancelling the work of a case when it closes."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_event_rows
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR

#: The result written on a work item a close cancelled (#2494).
CLOSED_ITEM_RESULT = "Cancelled: CTEM case {case_id} moved to {state} by {who}: nothing is left to decide."


#: The outcome written on a timer a close cancelled (#2494).
CLOSED_TIMER_OUTCOME = "cancelled: CTEM case {case_id} moved to {state}"


async def cancel_on_close(
    db: AsyncSession,
    case: CtemCase,
    *,
    state: str,
    actor: str,
    actor_kind: str,
    now: datetime,
    closed_at: datetime | None = None,
) -> int:
    """Cancel the open work items and armed timers of a case a person, an agent or the loop just closed (#2494, #3337).

    A closed case waits on nobody: its pending gates leave the bell and its loop
    items and reminders stop, as a delete and a retired-asset resolve already do
    (one helper, ``ctem_case_delete.cancel_case_work``). An agent closing the case
    from the run that answers one of its items keeps that held item, to complete it
    itself. A reopen (an expired acceptance, a manual reopen) files fresh items.
    *closed_at* (the cleanup of an earlier close, #3560): only the items, timers and
    evidence requests filed at or before it end; what came after is new work.
    Every gate still waiting gets its closing answer, option ``closed_with_case``
    (``gate_answers.pair_waits_on_close``, #4677), whoever closed it.
    Answers how many items were cancelled.
    """
    from app.services.ctem.cases.case_delete import cancel_case_work

    if actor_kind == "user":
        who = f"a person ({actor})"
    elif actor_kind == "system":
        # The loop's own close (a rescan at source, a passing validation, #3337).
        who = "the platform"
    else:
        who = f"{actor_kind} {actor}"
    items, _ = await cancel_case_work(
        db,
        case,
        item_result=CLOSED_ITEM_RESULT.format(case_id=case.id, state=state, who=who),
        timer_outcome=CLOSED_TIMER_OUTCOME.format(case_id=case.id, state=state),
        now=now,
        keep_held=actor_kind != "user",
        # The close is the decision: its cancelled loop item counts (#3251).
        count_decision=True,
        filed_before=closed_at,
        # A PIR desk draft card goes to the desk, never cancelled with the case (#5660).
        ended=f"moved to {state}",
    )
    if actor_kind == "system":
        # A case the platform closed asks no more facts (#3560): a reopen files fresh requests.
        await answer_open_evidence_requests(db, case, now=now, asked_before=closed_at)
    from app.services.ctem.cases.gate_answers import pair_waits_on_close

    # A closed case waits on nobody (#4677): every gate still waiting is answered closed_with_case.
    await pair_waits_on_close(db, case, now=now)
    return len(items)


#: The answer written on an evidence request a system close made obsolete (#3560).
OBSOLETE_EVIDENCE_REQUEST = "obsolete: case closed by the platform"


async def answer_open_evidence_requests(
    db: AsyncSession, case: CtemCase, *, now: datetime, asked_before: datetime | None = None
) -> int:
    """Answer every open evidence request of *case* as obsolete (#3560); answers how many.

    One ``evidence_request`` event ``answered`` per open request, naming the same thing
    (``evidence_requests.open_evidence_requests`` then lists none), its evidence
    :data:`OBSOLETE_EVIDENCE_REQUEST`. With *asked_before*, a request last opened after it
    is new and stays open. The caller commits.
    """
    from app.services.ctem.cases.evidence_requests import open_evidence_requests

    rows = await db.execute(
        select(CtemCaseEvent)
        .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "evidence_request")
        .order_by(CtemCaseEvent.at.asc())
    )
    history = list(rows.scalars())
    pending = open_evidence_requests(history)
    if asked_before is not None:
        bound = clock.as_utc(asked_before)
        opened: dict[str, datetime | None] = {}
        for event in history:
            if event.to_value != "answered":
                opened[" ".join(str(event.reason or "").lower().split())] = clock.as_utc(event.at)
        pending = [
            what
            for what in pending
            if (at := opened.get(" ".join(what.lower().split()))) is None or bound is None or at <= bound
        ]
    for what in pending:
        db.add(
            case_event_rows.stamped_event(
                case.id,
                SYSTEM_ACTOR,
                "evidence_request",
                to_value="answered",
                reason=what,
                evidence=OBSOLETE_EVIDENCE_REQUEST,
                at=now,
            )
        )
    return len(pending)
