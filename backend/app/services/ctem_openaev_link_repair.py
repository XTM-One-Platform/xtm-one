# SPDX-License-Identifier: Apache-2.0

"""#4566: one-off repair of the OpenAEV signals whose source link is the OpenAEV home.

OpenAEV posts its instance base URL as ``platform_url`` in every webhook delivery, and before
#4566 the listener stored it as is in ``evidence.platform_url``: the Loop trace and the case rows
linked every OpenAEV finding, asset, scenario and simulation to the OpenAEV home. The listener
now stores the object's own page (:func:`~app.services.ctem_signal_listeners.openaev_object_url`);
this repair rewrites the stored signals the same way, from their ``resource_type`` and
``source_external_id``. A signal of a type with no OpenAEV detail route loses the link (never the
home). Nothing else of the signal changes.

Idempotent: a repaired link names its object and is never selected again. :func:`run_upgrade_repair`
runs it once per :data:`UPGRADE_REPAIR_VERSION`, at boot, on one replica at a time (an advisory lock),
with a Redis marker.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: Rows one page reads; a call reads every page.
PAGE = 500
#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4566"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:openaev-link-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-openaev-link-repair"
#: The source providers an OpenAEV signal is recorded under (``openbas``: the former name).
_PROVIDERS = ("openaev", "openbas")


def repaired_evidence(evidence: dict[str, Any], external_id: str | None) -> dict[str, Any] | None:
    """The evidence with its OpenAEV link on the object, ``None`` when it needs no change (pure).

    A stored ``platform_url`` that names no object (the instance base) becomes the object's page,
    or is dropped when the signal's type has no detail route.
    """
    from app.services.ctem_signal_listeners import openaev_object_url

    stored = evidence.get("platform_url")
    if not isinstance(stored, str) or not stored.strip():
        return None
    url = openaev_object_url(stored, evidence.get("resource_type"), external_id)
    if url == stored:
        return None
    out = dict(evidence)
    if url:
        out["platform_url"] = url
    else:
        out.pop("platform_url", None)
    return out


async def repair(db: AsyncSession, *, now: datetime | None = None, page: int = PAGE) -> dict[str, int]:
    """Rewrite the home links of the stored OpenAEV signals on *db*; the counts. The caller commits."""
    at = now or datetime.now(UTC)
    size = max(1, int(page))
    out = {"scanned": 0, "linked": 0, "unlinked": 0}
    after: uuid.UUID | None = None
    while True:
        query = select(CtemSignal).where(CtemSignal.source_provider.in_(_PROVIDERS))
        if after is not None:
            query = query.where(CtemSignal.id > after)
        rows = list((await db.execute(query.order_by(CtemSignal.id).limit(size))).scalars())
        for row in rows:
            out["scanned"] += 1
            evidence = row.evidence if isinstance(row.evidence, dict) else {}
            fixed = repaired_evidence(evidence, row.source_external_id)
            if fixed is None:
                continue
            out["linked" if "platform_url" in fixed else "unlinked"] += 1
            row.evidence = fixed
            row.updated_at = at
        await db.flush()
        if len(rows) < size:
            break
        after = rows[-1].id
    if out["linked"] or out["unlinked"]:
        from app.models.ctem_case import CtemCase
        from app.services.ctem_cases_view import forget_all_views

        # The cached case views carry the old link: the next read of each viewer rebuilds them.
        verticals = {str(v or "cyber") for v in (await db.execute(select(CtemCase.vertical).distinct())).scalars()}
        for vertical in sorted(verticals or {"cyber"}):
            await forget_all_views(vertical)
    logger.info("CTEM #4566 OpenAEV link repair: %s", out)
    return out


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM OpenAEV link repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM OpenAEV link repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#4566: run :func:`repair` once per repair version, at boot, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals = {"scanned": 0, "linked": 0, "unlinked": 0}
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
        logger.info("CTEM #4566 OpenAEV link repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM OpenAEV link repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = ["UPGRADE_REPAIR_VERSION", "repair", "repaired_evidence", "run_upgrade_repair"]
