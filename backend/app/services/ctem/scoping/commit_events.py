# SPDX-License-Identifier: Apache-2.0

"""Case events a transaction owes, raised once it commits (#6580).

A signal joins a case on many paths: a recording, a background pass, a person's re-check, a repair. Some hold no
:class:`pending_events.PendingEvents` to publish, and an event they skipped was never raised by anyone.
:func:`on_commit` keeps such events on the session, tagged with the innermost transaction that can end on its own
(``core.session_transactions``): a savepoint or a root transaction rolled back drops them with the rows they
speak of, and the durable commit publishes them.

The layer that publishes registers itself (:func:`publish_with`, called by ``cases.case_publish``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from app.core.session_transactions import enclosing_transaction, innermost_transaction, transaction_within
from app.services.ctem.scoping import pending_events

logger = logging.getLogger(__name__)

#: ``Session.info`` key of the ``(transaction, events)`` pairs waiting for the commit.
_WAITING = "ctem_case_events_on_commit"

Publisher = Callable[[pending_events.PendingEvents], Awaitable[Any]]

_publishers: list[Publisher] = []
#: The publish tasks in flight (asyncio keeps weak references only).
_in_flight: set[asyncio.Task[None]] = set()


def publish_with(publisher: Publisher) -> None:
    """Name what publishes the events after the commit; the last one named wins."""
    _publishers[:] = [publisher]


def on_commit(db: AsyncSession) -> pending_events.PendingEvents:
    """Events published when the transaction in progress on *db* commits, dropped when it rolls back."""
    session = db.sync_session
    for name, listener in (("after_commit", _committed), ("after_transaction_end", _ended)):
        if not event.contains(Session, name, listener):
            event.listen(Session, name, listener)
    events = pending_events.PendingEvents()
    # Begun here when nothing ran yet: the events belong to the transaction their rows are written in.
    transaction = innermost_transaction(session) or session.begin()
    session.info.setdefault(_WAITING, []).append((transaction, events))
    return events


def _committed(session: Session) -> None:
    """Publish what the root transaction committed; a released savepoint hands its events to the enclosing one."""
    waiting: list[tuple[SessionTransaction | None, pending_events.PendingEvents]] = session.info.pop(_WAITING, [])
    if not waiting:
        return
    released = session.get_nested_transaction()
    if released is not None:
        parent = enclosing_transaction(released.parent)
        session.info[_WAITING] = [
            (parent if transaction_within(owner, released) else owner, events) for owner, events in waiting
        ]
        return
    owed = pending_events.PendingEvents()
    for _owner, events in waiting:
        owed.items.extend(events.items)
        owed.frames.extend(events.frames)
        owed.verticals |= events.verticals
    if not (owed.items or owed.frames or owed.verticals):
        return
    try:
        task = asyncio.get_running_loop().create_task(_publish(owed))
    except RuntimeError:  # the rows are committed: the stall sweep raises a case left with an outdated decision
        logger.warning("%d CTEM case event(s) committed outside an event loop: not published", len(owed.items))
        return
    _in_flight.add(task)
    task.add_done_callback(_in_flight.discard)


async def _publish(events: pending_events.PendingEvents) -> None:
    names = [name for name, _data, _event_id in events.items]
    if not _publishers:
        logger.error("CTEM case events not published, no publisher is registered: %s", names)
        return
    try:
        await _publishers[0](events)
    except Exception:
        logger.warning("CTEM case events not published after the commit: %s", names, exc_info=True)


def _ended(session: Session, transaction: SessionTransaction) -> None:
    """Drop the events of a transaction that ended without committing them."""
    waiting = session.info.get(_WAITING)
    if not waiting:
        return
    if transaction.parent is None:
        del session.info[_WAITING]
        return
    session.info[_WAITING] = [pair for pair in waiting if not transaction_within(pair[0], transaction)]
