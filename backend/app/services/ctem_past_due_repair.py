# SPDX-License-Identifier: Apache-2.0

"""#4383: one-off repair, at upgrade, of the work a case close left open.

Before #4383 a case close (``ctem_case_delete.cancel_case_work``) cancelled its items
with a bulk write that never superseded the fleet health ``past_due`` cards about them,
so a card filed as a plain decision (no ``blocked_on``) stayed open on a person's bell
after the case ended. The close now cancels those cards; this repair ends the ones left
before it:

* every open ``fleet-health:*:past_due:<item id>`` card whose item is done or cancelled
  (``fleet_health_cards.cancel_orphaned_past_due_cards``), its result naming the cause;
* every open item whose key holds the id of a closed case (``CLOSED_STATES``) and was
  filed at or before the close, whatever its prefix (an agent's ``sla-brief:<case id>``,
  which the ``ctem:`` heal of #3560 never selects): ``ctem_case_delete.cancel_case_work``
  bounded by the close time, so a held item stays with its run and new work stays open;
  the case's evidence requests are left as they are.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, at boot, on
one replica at a time (an advisory lock), with a Redis marker. Both passes are idempotent:
a second call finds nothing to cancel.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4383"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:past-due-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-past-due-repair"
#: A UUID written in a correlation key.
_UUID_IN_KEY = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: Case ids one read names.
CASE_READ_BATCH = 500
#: The result of an item the repair cancelled on a closed case.
CLOSED_CASE_ITEM_RESULT = (
    "Cancelled at upgrade (#4383): CTEM case {case_id} is {state}; this item was filed before the close "
    "and nothing is left to decide."
)
#: The outcome of a timer the repair cancelled on a closed case.
CLOSED_CASE_TIMER_OUTCOME = "cancelled at upgrade (#4383): CTEM case {case_id} is {state}"


def case_ids_in_key(key: object) -> list[uuid.UUID]:
    """The UUIDs a correlation key holds, in order, each once."""
    if not isinstance(key, str):
        return []
    found: list[uuid.UUID] = []
    for raw in _UUID_IN_KEY.findall(key):
        value = uuid.UUID(raw)
        if value not in found:
            found.append(value)
    return found


async def cancel_closed_case_items(db: AsyncSession, *, now: datetime | None = None) -> int:
    """End the open items keyed with the id of a closed case, filed at or before its close (#4383).

    Answers how many cases were healed. A held item (a run's) never selects its case, and
    :func:`ctem_case_delete.cancel_case_work` keeps it and anything filed after the close. The
    caller commits.
    """
    from app.models.ctem_case import CLOSED_STATES, CtemCase
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services import ctem_cases as rules
    from app.services.ctem_case_delete import cancel_case_work, filed_at

    now = now or datetime.now(UTC)
    rows = (
        await db.execute(
            select(WorkItem.correlation_key, WorkItem.payload, WorkItem.created_at).where(
                WorkItem.status.notin_(WORK_ITEM_TERMINAL_STATUSES),
                WorkItem.claimed_by_run_id.is_(None),
            )
        )
    ).all()
    oldest: dict[uuid.UUID, datetime] = {}
    for key, payload, created in rows:
        filed = filed_at(created, payload)
        if filed is None:
            continue
        for case_id in case_ids_in_key(key):
            if case_id not in oldest or filed < oldest[case_id]:
                oldest[case_id] = filed
    if not oldest:
        return 0
    ids = list(oldest)
    healed = 0
    for start in range(0, len(ids), CASE_READ_BATCH):
        chunk = ids[start : start + CASE_READ_BATCH]
        cases = (
            (await db.execute(select(CtemCase).where(CtemCase.id.in_(chunk), CtemCase.state.in_(CLOSED_STATES))))
            .scalars()
            .all()
        )
        for case in cases:
            closed_at = rules.as_utc(case.state_since)
            filed = oldest.get(case.id)
            if closed_at is None or filed is None or filed > closed_at:
                continue
            items, _ = await cancel_case_work(
                db,
                case,
                item_result=CLOSED_CASE_ITEM_RESULT.format(case_id=case.id, state=case.state),
                timer_outcome=CLOSED_CASE_TIMER_OUTCOME.format(case_id=case.id, state=case.state),
                now=now,
                keep_held=True,
                filed_before=closed_at,
            )
            if items:
                healed += 1
    return healed


async def repair(db: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """The two passes of the repair on *db*; the counts. The caller commits."""
    from app.services.fleet_health_cards import (
        cancel_orphaned_past_due_cards, publish_after_commit)

    now = now or datetime.now(UTC)
    cases = await cancel_closed_case_items(db, now=now)
    cards = await cancel_orphaned_past_due_cards(db, now=now)
    publish_after_commit(db, cards)
    return {"cases_healed": cases, "cards_cancelled": len(cards)}


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM past_due repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM past_due repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#4383: run :func:`repair` once per repair version, at boot, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals = {"cases_healed": 0, "cards_cancelled": 0}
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
                    totals = await repair(db)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4383 past_due repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM past_due repair at upgrade not run: %s", format_exception_message(exc))
    return totals
