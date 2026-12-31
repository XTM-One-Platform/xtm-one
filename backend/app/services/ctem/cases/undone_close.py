# SPDX-License-Identifier: Apache-2.0

"""The issues a close closed, open again when that close is undone (#7484).

A case that reopens with every issue closed says nothing is left to do on the devices its issues name. The issues the
close itself closed (their newest ``issue_closed`` event is of the instant of the close) reopen in the same write. One
its source closed stays closed: the source said it, not the close.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem.cases import source_closed
from app.services.ctem.core import clock
from app.services.ctem.risks import case_events
from app.services.ctem.scoping.case_history import PROVEN_STATES

REOPENED = "the close that closed this issue was undone"


async def closed_issues(db: AsyncSession, case: CtemCase) -> list[tuple[CtemCaseIssue, CtemCaseEvent]]:
    """The closed issues of *case*, each with its newest close; one closed with no event is left out."""
    closed = select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(False))
    issues = {f"{i.source}:{i.external_id}": i for i in (await db.execute(closed)).scalars()}
    if not issues:
        return []
    events = await db.execute(
        select(CtemCaseEvent)
        .where(
            CtemCaseEvent.case_id == case.id,
            CtemCaseEvent.kind == "issue_closed",
            CtemCaseEvent.issue.in_(sorted(issues)),
        )
        .order_by(CtemCaseEvent.at.asc())
    )
    newest = {str(event.issue): event for event in events.scalars()}
    return [(issues[key], event) for key, event in newest.items()]


def reopen_issues(
    db: AsyncSession, case: CtemCase, issues: Sequence[CtemCaseIssue], *, reason: str, actor: str, now: datetime
) -> int:
    """Open *issues* again, each with its event; how many. The caller commits."""
    for issue in issues:
        issue.open = True
        db.add(
            case_events.case_event(
                case.id, actor, "issue_reopened", now, issue=f"{issue.source}:{issue.external_id}", reason=reason
            )
        )
    return len(issues)


async def reopen_with_case(
    db: AsyncSession, case: CtemCase, target: str, *, actor: str, now: datetime, states: Collection[str] = PROVEN_STATES
) -> int:
    """Reopen the issues the close of *case* closed, when it moves from it to an open *target*; how many.

    Called before the state is written: ``state_since`` is then the instant of the close.
    """
    if case.state not in states or target not in OPEN_STATES or case.state_since is None:
        return 0
    closed_at = clock.as_utc(case.state_since)
    undone = [
        issue
        for issue, event in await closed_issues(db, case)
        if clock.as_utc(event.at) == closed_at and not await source_closed.closed_by_source(db, issue)
    ]
    return reopen_issues(db, case, undone, reason=REOPENED, actor=actor, now=now)


__all__ = ["REOPENED", "closed_issues", "reopen_issues", "reopen_with_case"]
