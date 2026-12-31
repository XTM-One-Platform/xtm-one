# SPDX-License-Identifier: Apache-2.0

"""The facts that count as new for a held decision."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import NamedTuple

from sqlalchemy import case as sql_case
from sqlalchemy import null, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCase, CtemCaseEvent
from app.services.ctem.cases import cancel_holds
from app.services.ctem.core import clock
from app.services.ctem.risks import accepted_risks

#: The case events that change its facts (#4312): a validation result, a new signal or member, a
#: member reopened, a fix target moved, another case merged in (#5636: a fold brings its members, and
#: ``merge_cases`` keeps the moved events' own times, so its ``merge`` event is the only new one), a
#: change applied through a bound integration (#6037: the outcome of the step a person approved). A
#: person's cancel or answer of a decision holds until one of them, a new risk record
#: (:data:`RISK_FACT_KIND`), or a reopen.
FACT_EVENT_KINDS: tuple[str, ...] = (
    "validation",
    "signal",
    "issue_added",
    "issue_reopened",
    "retargeted",
    "merge",
    "applied_change",
)


#: A risk record is a fact change only at a scenario and stage the case had no record for (#6037): the
#: scenario a preparatory answer asked to create and price, or the plan's or re-test's new stage. The same
#: scenario recorded again at the same stage moves nothing, so a re-record never lifts a hold (#4312).
RISK_FACT_KIND = "risk"


def _event_order(event: CtemCaseEvent) -> datetime:
    return clock.as_utc(event.at) or datetime.min.replace(tzinfo=UTC)


def last_fact_change(events: list[CtemCaseEvent]) -> datetime | None:
    """When the case's facts last changed (#4312): its newest fact event, new risk record or reopen, else None."""
    newest: datetime | None = None
    priced: set[tuple[str | None, str | None]] = set()
    for event in sorted(events, key=_event_order):
        reopen = event.kind == "state" and event.from_value in CLOSED_STATES and event.to_value in OPEN_STATES
        fact = event.kind in FACT_EVENT_KINDS or reopen
        if event.kind == RISK_FACT_KIND:
            pair = (event.from_value, event.to_value)
            fact = pair not in priced
            priced.add(pair)
        if fact:
            at = clock.as_utc(event.at)
            if at is not None and (newest is None or at > newest):
                newest = at
    return newest


class Held(NamedTuple):
    """The finished decision that holds: its status and end, who cancelled it when known, its work item."""

    status: str
    completed_at: datetime
    cancelled_by: str | None = None
    item_id: object = None


async def held_decision(db: AsyncSession, case: CtemCase, key: str, events: list[CtemCaseEvent]) -> Held | None:
    """The newest decision *key* a person cancelled or answered since the facts last changed (#4312).

    That work item, else None. Such a decision is not filed
    again by ``sla_breached``, ``stalled`` or a later run until a new validation result, a new
    signal or member, another case merged in (#5636), a change applied or a risk recorded at a new
    scenario or stage (#6037: the outcome of a preparatory or approved step), or a reopen.

    A cancel that is not a person's never holds (``cancel_holds.persons_cancel``, the rule the stall sweep
    reads too): one the platform wrote (#4388) or asked for (#4391, #4435), and a card its agent withdrew
    before anyone answered (#7462).

    Nor does the accept of a part of the case (#7465): the devices its card left out have no decision yet. Only the
    newest decision is read, so the answer to the next card holds as any other.
    """

    from app.models.work_item import WorkItem
    from app.services.work_item_case_decision_fold import PLATFORM_CANCEL_KEY

    row = (
        await db.execute(
            select(
                WorkItem.status,
                # No date for the accept of a part of the case: it holds nothing (#7465).
                sql_case((accepted_risks.accepted_part(case.id, WorkItem.id), null()), else_=WorkItem.completed_at),
                WorkItem.payload[cancel_holds.CANCELLED_BY_KEY].as_string(),
                WorkItem.id,
            )
            .where(
                WorkItem.correlation_key == key,
                WorkItem.status.in_(("done", "cancelled")),
                WorkItem.completed_at.is_not(None),
                WorkItem.payload[PLATFORM_CANCEL_KEY].as_string().is_(None),
                or_(WorkItem.status == "done", cancel_holds.persons_cancel()),
            )
            .order_by(WorkItem.completed_at.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    completed = clock.as_utc(row[1])
    changed = last_fact_change(events)
    if completed is None or (changed is not None and changed >= completed):
        return None
    return Held(str(row[0]), completed, *row[2:])
