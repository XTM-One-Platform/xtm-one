# SPDX-License-Identifier: Apache-2.0

"""#6033: re-address, once at upgrade, the open case gates an agent sent to one person.

Before #6033 a case gate an agent filed through ``create_work_item`` (``ctem:production-change:<case>``,
``ctem:accept-risk:<case>`` and the other :data:`decision_route.CASE_GATE_PREFIXES`) took the
recipient the agent named: a team-owned case's decision waited for one member while the case's route
(#5151) gives it to the team (``group:<owner_group_id>``). Now the write follows the route.

This repair finds the open ``needs_human`` case gates that wait for a single person (``waits_for_user_id``
set, no group) on an open case whose route is a group, and re-addresses each to the route: a note on top
naming the route and the person it waited for, ``decision_routed_at`` stamped, and the open ``decisions``
row moved with it (``work_item_group_reroute.sync_open_decision``). An answered card is never touched (the
answer clears ``needs_human``), nor a card already addressed to a group. Idempotent: a moved card waits for
a group, so a second run finds nothing. Bounded: at most :data:`REPAIR_LIMIT` cards per run.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a time (an
advisory lock), with a Redis marker (``ctem_upgrade_repairs``).
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6033"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:case-gate-route-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-case-gate-route-repair"
#: Most cards one run moves.
REPAIR_LIMIT = 2000
#: The note written on top of a moved card.
MOVE_NOTE = "Decision moved to the case owner {recipient} ({via}, #6033): it waited for one person ({person})."


async def reroute_single_person_gates(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Move the open case gates waiting for one person to their case's group route; how many. The caller commits."""
    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem.cases import decision_route
    from app.services.ctem.decisions import decision_routing as routing
    from app.services.work_item_case_decision_fold import prepend_note
    from app.services.work_item_group_reroute import sync_open_decision

    now = now or datetime.now(UTC)
    items = list(
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.needs_human.is_(True),
                    WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                    WorkItem.waits_for_user_id.is_not(None),
                    or_(*(WorkItem.correlation_key.like(f"{prefix}%") for prefix in decision_route.CASE_GATE_PREFIXES)),
                )
                .order_by(WorkItem.created_at)
                .limit(REPAIR_LIMIT)
            )
        ).scalars()
    )
    by_case: dict[uuid.UUID, list[Any]] = {}
    for item in items:
        if item.waits_for_group_ids:
            continue
        case_id = routing.gate_case_id(item.correlation_key)
        if case_id is not None:
            by_case.setdefault(case_id, []).append(item)
    if not by_case:
        return 0
    cases = (
        (await db.execute(select(CtemCase).where(CtemCase.id.in_(list(by_case)), CtemCase.state.in_(OPEN_STATES))))
        .scalars()
        .all()
    )
    moved = 0
    for case in cases:
        route = await decision_route.route_decision(db, case)
        if not route.group_ids:
            # Only a group route widens a single-person card; a person route is the owner's own call.
            continue
        user_id, group_ids = decision_route.card_target(route)
        for item in by_case.get(case.id, []):
            person = item.waits_for_user_id
            item.waits_for_user_id = user_id
            item.waits_for_group_ids = group_ids
            item.payload = {**(item.payload or {}), decision_route.MOVED_AT_KEY: now.isoformat()}
            prepend_note(item, MOVE_NOTE.format(recipient=route.recipient, via=route.via, person=person), now)
            await db.flush()
            try:
                async with db.begin_nested():
                    await sync_open_decision(db, item, "groups")
            except Exception:  # a database without the decisions store: the work item alone is the record
                logger.info("CTEM case gate %s: decision row not updated", item.id, exc_info=True)
            moved += 1
    return moved


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM case gate route repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM case gate route repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#6033: :func:`reroute_single_person_gates` once per repair version, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals = {"gates_moved": 0}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    totals["gates_moved"] = await reroute_single_person_gates(db)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6033 case gate route repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM case gate route repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "MOVE_NOTE",
    "UPGRADE_REPAIR_VERSION",
    "reroute_single_person_gates",
    "run_upgrade_repair",
]
