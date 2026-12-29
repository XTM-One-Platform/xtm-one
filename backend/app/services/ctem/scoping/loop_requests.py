# SPDX-License-Identifier: Apache-2.0

"""Requests to run the case loop."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.core import clock
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import pending_events

#: A person or a supervising run asked the loop to run again on one open case (#4353), e.g. an approved re-scope.
CASE_RESCOPE_REQUESTED = "ctem_case.rescope_requested"


#: The case history kind written with it: actor, reason.
LOOP_REQUESTED = "loop_requested"


#: A second ask on the same case within this window raises nothing and writes nothing (#4353).
LOOP_REQUEST_WINDOW = timedelta(minutes=10)


#: Signals joining a case within this window of one another ask the loop once (#6580).
JOIN_BURST_WINDOW = timedelta(minutes=1)


def recent_loop_request(
    history: list[Any], now: datetime, *, window: timedelta = LOOP_REQUEST_WINDOW
) -> datetime | None:
    """When the newest ``loop_requested`` row of *history* was written, if within *window* of *now*."""
    newest: datetime | None = None
    for event in history:
        if getattr(event, "kind", None) != LOOP_REQUESTED:
            continue
        at = clock.as_utc(getattr(event, "at", None))
        if at is not None and (newest is None or at > newest):
            newest = at
    if newest is None or now - newest >= window:
        return None
    return newest


def request_loop(
    db: AsyncSession,
    events: pending_events.PendingEvents | None,
    case: CtemCase,
    *,
    actor: str,
    reason: str,
    history: list[Any],
    now: datetime,
    window: timedelta = LOOP_REQUEST_WINDOW,
) -> bool:
    """Ask the loop to run again on one open *case* (#4353); whether asked.

    A state change alone raises no event, and a case whose remediation decision a person keeps
    open is never raised ``stalled``: an approved re-scope had no way to start the loop. This
    writes one ``loop_requested`` row (actor, reason) and queues ``ctem_case.rescope_requested``,
    raised by the caller's ``publish_pending`` after its commit. A second ask within
    *window* (a retry, a double click) writes and raises nothing. The caller
    has checked the case is open and readable by *actor*.
    """
    if recent_loop_request(history, now, window=window) is not None:
        return False
    text = " ".join((reason or "").split())[:2000]
    db.add(case_events.case_event(case.id, actor, LOOP_REQUESTED, now, reason=text or None))
    if events is not None:
        data = pending_events.case_data(case)
        data["requested_by"] = actor
        events.add(
            CASE_RESCOPE_REQUESTED, data, pending_events.event_id_of(CASE_RESCOPE_REQUESTED, case, now.isoformat())
        )
    return True
