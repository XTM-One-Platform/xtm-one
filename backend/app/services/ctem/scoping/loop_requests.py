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


#: A person asked for a check of one open case (#7377): read again, record, nothing launched (``case_check``).
CASE_CHECK_REQUESTED = "ctem_case.check_requested"


#: The case history kind written with it: actor, reason.
LOOP_REQUESTED = "loop_requested"


#: The ``to_value`` of the ``loop_requested`` row of a check (#7377); a loop request has none.
CHECK = "check"


#: A second ask on the same case within this window raises nothing and writes nothing (#4353).
LOOP_REQUEST_WINDOW = timedelta(minutes=10)


#: Signals joining a case within this window of one another ask the loop once (#6580).
JOIN_BURST_WINDOW = timedelta(minutes=1)


def is_check_request(event: Any) -> bool:
    """Whether a history row is a person's ask for a check (#7377)."""
    return getattr(event, "kind", None) == LOOP_REQUESTED and getattr(event, "to_value", None) == CHECK


def is_loop_request(event: Any) -> bool:
    """Whether a history row asked for the whole loop; a check does not."""
    return getattr(event, "kind", None) == LOOP_REQUESTED and getattr(event, "to_value", None) != CHECK


def recent_loop_request(
    history: list[Any], now: datetime, *, window: timedelta = LOOP_REQUEST_WINDOW, checks: bool = False
) -> datetime | None:
    """When the loop was last asked on the case of *history*, if within *window* of *now*.

    A check counts only with *checks*: a check hands the case over to the loop whenever it ends (#7377).
    """
    newest: datetime | None = None
    for event in history:
        if not (is_loop_request(event) or (checks and is_check_request(event))):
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
    check: bool = False,
) -> bool:
    """Ask the loop to run again on one open *case* (#4353); whether asked.

    A state change alone raises no event, and a case whose remediation decision a person keeps
    open is never raised ``stalled``: an approved re-scope had no way to start the loop. This
    writes one ``loop_requested`` row (actor, reason) and queues ``ctem_case.rescope_requested``,
    raised by the caller's ``publish_pending`` after its commit. A second ask within
    *window* (a retry, a double click) writes and raises nothing. The caller
    has checked the case is open and readable by *actor*.

    With *check* it asks for a check of the case instead (#7377): the row says so and
    ``ctem_case.check_requested`` is queued. Any request within *window* refuses a check.
    """
    if recent_loop_request(history, now, window=window, checks=check) is not None:
        return False
    text = " ".join((reason or "").split())[:2000]
    to_value = CHECK if check else None
    db.add(case_events.case_event(case.id, actor, LOOP_REQUESTED, now, to_value=to_value, reason=text or None))
    if events is not None:
        data = pending_events.case_data(case)
        data["requested_by"] = actor
        name = CASE_CHECK_REQUESTED if check else CASE_RESCOPE_REQUESTED
        events.add(name, data, pending_events.event_id_of(name, case, now.isoformat()))
    return True
