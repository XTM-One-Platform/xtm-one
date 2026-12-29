# SPDX-License-Identifier: Apache-2.0

"""#4802: reopen, once at upgrade, the work items another case's close cancelled.

Before #4802 ``ctem_case_delete._belongs_to`` matched a work item to a case on any UUID the case
recorded as a validation ``ref``, written in the item's description. An agent-status read records
the OpenAEV asset id as its ref, and that id is shared by every case on the asset: closing one case
cancelled the re-test item of another (``ctem:f1:retest:<B>`` ended with ``Cancelled: CTEM case <A>
moved to resolved ...``), and the other case sat in ``validating`` with nothing to wake it.

This repair finds the cancelled items whose result names a case (a close, a retired-asset resolve
or a delete) different from the case their own key or payload names, while their own case is still
open, and reopens them: status ``open``, ``not_before`` now, result and completion cleared, a note
on top. A case's own cancelled items are never touched. Idempotent: a reopened item is no longer
cancelled, so a second run finds nothing. Bounded: at most :data:`REPAIR_LIMIT` items per run.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a
time (an advisory lock), with a Redis marker (``ctem_upgrade_repairs``).
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.services.ctem.cases import case_delete

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4802"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:cross-case-cancel-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-cross-case-cancel-repair"
#: Most items one run reopens.
REPAIR_LIMIT = 2000
#: The note written on top of a reopened item.
REOPEN_NOTE = "reopened: cancelled by the close of another case (CTEM case {other}, #4802)"
#: The results a close, a retired-asset resolve and a delete write start with this, then the case id.
RESULT_LEAD = "Cancelled: CTEM case "
_RESULT_CASE = re.compile(
    r"^Cancelled: CTEM case ([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)


def result_case(result: object) -> uuid.UUID | None:
    """The case a cancellation *result* names (``Cancelled: CTEM case <id> ...``), else ``None``."""
    found = _RESULT_CASE.match(str(result or ""))
    return uuid.UUID(found.group(1)) if found else None


def own_case(key: object, payload: object) -> uuid.UUID | None:
    """The case an item names as its own: ``case_id_of`` (payload ``case_id``, a ``ctem:`` key), else ``ctem_case_id``."""
    from app.services.work_item_ctem_case import case_id_of

    found = case_id_of(key, payload)
    if found is not None:
        return found
    if isinstance(payload, dict) and payload.get(case_delete.CASE_LINK_FIELD):
        try:
            return uuid.UUID(str(payload[case_delete.CASE_LINK_FIELD]).strip())
        except ValueError:
            return None
    return None


async def reopen_cross_case_cancels(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Reopen the items cancelled by another case's close whose own case is still open; how many. The caller commits."""
    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.models.work_item import WorkItem
    from app.services.work_item_case_decision_fold import prepend_note

    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.status == "cancelled",
                    WorkItem.result.like(f"{RESULT_LEAD}%"),
                    or_(
                        WorkItem.correlation_key.like("ctem:%"),
                        WorkItem.payload["ctem_case_id"].as_string().is_not(None),
                        WorkItem.payload["case_id"].as_string().is_not(None),
                    ),
                )
                .order_by(WorkItem.completed_at.desc())
                .limit(REPAIR_LIMIT * 5)
            )
        ).scalars()
    )
    wrong: list[tuple[Any, uuid.UUID, uuid.UUID]] = []
    for item in rows:
        other = result_case(item.result)
        own = own_case(item.correlation_key, item.payload)
        if other is None or own is None or other == own:
            continue
        wrong.append((item, own, other))
    if not wrong:
        return 0
    owners = {own for _, own, _ in wrong}
    open_ids = set(
        (
            await db.execute(select(CtemCase.id).where(CtemCase.id.in_(owners), CtemCase.state.in_(OPEN_STATES)))
        ).scalars()
    )
    reopened = 0
    for item, own, other in wrong:
        if own not in open_ids or reopened >= REPAIR_LIMIT:
            continue
        item.status = "open"
        item.not_before = now
        item.result = None
        item.completed_at = None
        prepend_note(item, REOPEN_NOTE.format(other=other), now)
        reopened += 1
    return reopened


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM cross-case cancel repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM cross-case cancel repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#4802: :func:`reopen_cross_case_cancels` once per repair version, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals = {"items_reopened": 0}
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
                    totals["items_reopened"] = await reopen_cross_case_cancels(db)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4802 cross-case cancel repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM cross-case cancel repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "REOPEN_NOTE",
    "UPGRADE_REPAIR_VERSION",
    "own_case",
    "reopen_cross_case_cancels",
    "result_case",
    "run_upgrade_repair",
]
