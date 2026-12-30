# SPDX-License-Identifier: Apache-2.0

"""Publishing the pending events of cases."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_announce, case_demo, case_routing, view_generation
from app.services.ctem.core import loop_stream
from app.services.ctem.scoping import commit_events, pending_events

#: Most never-announced cases one sweep announces.
ANNOUNCE_BATCH = 200


async def announce_unannounced(
    db: AsyncSession, *, events: pending_events.PendingEvents | None, now: datetime | None = None
) -> int:
    """Raise ``ctem_case.opened`` once for every open case never announced; answers how many. The caller commits.

    The backfill of the cases a source read or a manual split wrote before
    they raised their own event (dev-docs/ctem-cases.md section 4.3): a case
    is announced when it holds an ``announced`` event, or a ``created`` event
    from a signal (``open_from_signal`` raised it). Idempotent: the written
    ``announced`` event keeps the case out of every later pass.
    """
    if events is None:
        return 0

    done = exists().where(
        CtemCaseEvent.case_id == CtemCase.id,
        or_(
            CtemCaseEvent.kind == case_announce.ANNOUNCED,
            (CtemCaseEvent.kind == "created") & CtemCaseEvent.reason.like("signal %"),
        ),
    )
    rows = (
        (
            await db.execute(
                select(CtemCase)
                .where(CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False), ~done)
                .order_by(CtemCase.created_at.asc())
                .limit(ANNOUNCE_BATCH)
            )
        )
        .scalars()
        .all()
    )
    for case in rows:
        case_announce.announce(db, case, events, now or datetime.now(UTC), reason="backfill")
    return len(rows)


async def publish_pending(events: pending_events.PendingEvents | None) -> int:
    """Drop the stale viewer views, then raise the live frames and the collected case events (after the commit); how many events were published.

    The views go first: a web app that refetches on a live frame reads the case at once.
    """
    if not events:
        return 0
    if events.verticals:
        for vertical in sorted(events.verticals):
            await view_generation.forget_all_views(vertical)
        events.verticals.clear()
    if events.frames:
        frames, events.frames = events.frames, []
        await loop_stream.publish_case_updates(frames)
    if not events.items:
        return 0

    # A demo case raises no case event (#3475): no listener, no loop step, no notification.
    events.items = await case_demo.drop_demo_events(events.items)
    if not events.items:
        return 0
    from app.services.platform_events import publish

    # Exactly one fleet hears each case event: its owner, computed now (#1390).
    await case_routing.stamp_owners(data for _name, data, _eid in events.items)
    published = 0
    for name, data, event_id in events.items:
        if await publish(name, data, event_id=event_id):
            published += 1
    events.items.clear()
    return published


async def _publish_committed(events: pending_events.PendingEvents) -> None:
    """The events a transaction owed (:mod:`commit_events`), now that it committed."""
    await publish_pending(events)


commit_events.publish_with(_publish_committed)
