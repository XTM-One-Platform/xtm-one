# SPDX-License-Identifier: Apache-2.0

"""#5458: run the OpenCRQ supporting-asset syncs again, once at upgrade, so the split hosts merge.

Before #5458 ``connectors/opencrq_assets.read_assets`` read the detail (the identity properties)
of at most 500 supporting assets per run. Every other OpenCRQ record was stored with its name as
its only key (``apac-au-worker-028``), which never equals the hostname or FQDN another source holds
for the same machine (``worker-028.apac-au.example.io``): the store kept one OpenAEV asset and one
OpenCRQ asset for the same host, with no merge and no possible match.

The read now takes every detail. This repair queues every enabled inbound OpenCRQ ``assets`` sync
for the scheduler's next tick (:func:`sync.queue_now`): that run reads every detail, writes the
OpenCRQ records with their keys and rebuilds the organization's assets, so each split pair merges
through :func:`asset_identity.match_records` like any other. No administrator action is needed.

Idempotent: queueing a sync twice runs it once. :func:`run_upgrade_repair` runs it once per
:data:`UPGRADE_REPAIR_VERSION`, on one replica at a time (an advisory lock), with a Redis marker,
from ``ctem_upgrade_repairs``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "5458"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"inventory:opencrq-detail-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "inventory-opencrq-detail-repair"
#: The source and section whose syncs are queued again.
SOURCE = "opencrq"
SECTION = "assets"


async def queue_opencrq_asset_syncs(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Queue every enabled, unpaused inbound OpenCRQ ``assets`` sync for the next tick; how many. The caller commits."""
    from app.models.organization_profile import OrganizationContextSync as Sync
    from app.services.inventory.sync import queue_now

    when = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(Sync).where(
                    Sync.section == SECTION,
                    Sync.source == SOURCE,
                    Sync.direction == "inbound",
                    Sync.enabled.is_(True),
                    Sync.paused_reason == "",
                )
            )
        )
        .scalars()
        .all()
    )
    for sync in rows:
        queue_now(sync, when)
    return len(rows)


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("Inventory OpenCRQ detail repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("Inventory OpenCRQ detail repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#5458: :func:`queue_opencrq_asset_syncs` once per repair version, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals = {"syncs_queued": 0}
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
                    totals["syncs_queued"] = await queue_opencrq_asset_syncs(db)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("Inventory #5458 OpenCRQ detail repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("Inventory OpenCRQ detail repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "UPGRADE_REPAIR_VERSION",
    "queue_opencrq_asset_syncs",
    "run_upgrade_repair",
]
