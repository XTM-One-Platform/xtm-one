# SPDX-License-Identifier: Apache-2.0

"""Raising the owner changes of cases a fleet owns."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import case_publish, case_topics
from app.services.ctem.cases import case_routing as ctem_case_routing
from app.services.ctem.scoping import pending_events

logger = logging.getLogger(__name__)


async def raise_fleet_switches(before: list[ctem_case_routing.CaseFleet] | None, *, now: datetime | None = None) -> int:
    """Raise ``ctem_case.owner_changed`` (``owner_kind`` fleet) for each open case whose fleet changed (#4053).

    *before* is :func:`owners_before`, read before the change; the routing after it is read
    now, after the caller's commit. A case whose owning fleet is the same raises nothing.
    The event is stamped with the new owner, so the fleet taking the case hears it. Bounded
    by :data:`SCAN_MAX` open cases; how many were raised. Never raises.
    """
    if before is None:
        return 0
    from app.core.database import async_session

    now = now or datetime.now(UTC)
    try:
        async with async_session() as db:
            after = await ctem_case_routing.case_fleets(db)
            # A path no declaration names routes like any unlisted path (None stands for it).
            named = {p for f in (*before, *after) if f.paths for p in f.paths}
            if all(
                ctem_case_routing.owner_of(p, before) == ctem_case_routing.owner_of(p, after) for p in (None, *named)
            ):
                return 0
            cases = (
                (
                    await db.execute(
                        select(CtemCase)
                        .where(CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False))
                        .order_by(CtemCase.severity.asc().nulls_last(), CtemCase.sla_due_at.asc().nulls_last())
                        .limit(ctem_case_routing.SCAN_MAX)
                    )
                )
                .scalars()
                .all()
            )
            events = pending_events.PendingEvents()
            for case in cases:
                old, new = (
                    ctem_case_routing.owner_of(case.trigger_path, before),
                    ctem_case_routing.owner_of(case.trigger_path, after),
                )
                case_topics.queue_owner_changed(
                    events,
                    case,
                    from_owner=old,
                    to_owner=new,
                    owner_kind=case_topics.OWNER_KIND_FLEET,
                    at=now,
                    owner_fleet=new,
                )
        return await case_publish.publish_pending(events)
    except Exception:
        logger.warning("CTEM case owner_changed events of a fleet change not raised", exc_info=True)
        return 0


async def catch_up_after_change(fleet: Any, *, before: list[ctem_case_routing.CaseFleet] | None = None) -> int:
    """The catch-up after *fleet*'s case automations or declaration changed; 0 for a fleet declaring none.

    Every owner is caught up, not only *fleet*: the paths a paused fleet gives
    back are taken by the next owner at once, and an enabled fleet takes its own.
    *before* (:func:`owners_before`, read before the change) first raises
    ``ctem_case.owner_changed`` for each open case whose fleet switched (#4053).
    """
    if ctem_case_routing.parse_declaration(getattr(fleet, "case_ownership", None)) is None:
        return 0
    await raise_fleet_switches(before)
    return await ctem_case_routing.catch_up()
