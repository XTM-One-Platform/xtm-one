# SPDX-License-Identifier: Apache-2.0

"""#6334: the lens of an OpenCTI ``has`` signal follows what the scope gate resolved, never the delivery alone.

The OpenCTI listener records a ``Software has Vulnerability`` relationship on path 1 through the ``inside`` lens,
whoever's software it starts from. A vulnerability feed imports such edges for the whole market, so most of them
name a product the organization does not run: the gate parks them ``to_validate`` / ``subject_unresolved``, and
each one stood beside the ``world`` signal of the same CVE as if two lenses had seen it inside.

:func:`settled_lens` is the rule the gate store applies after each decision: an OpenCTI ``has`` signal whose
subject resolved to nothing of the organization is world knowledge (``world``); one that resolved (a stack product,
an asset, a shipped product) is ``inside``. Any other signal keeps its lens.

:func:`relabel_has_lens` applies the same rule to the rows decided before it (one ``UPDATE`` per direction), and
:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a time (an advisory
lock), with a Redis marker (``ctem_upgrade_repairs``). Idempotent: a relabelled row no longer matches.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6334"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:has-lens-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-has-lens-repair"

#: The provider and the evidence ``stix_type`` of the signals the rule concerns.
PROVIDER = "opencti"
HAS_STIX_TYPE = "relationship:has"
#: The decision reason of a subject that resolved to nothing of the organization.
UNRESOLVED_REASON = "subject_unresolved"


def settled_lens(provider: object, evidence: object, reason_code: object, lens: str) -> str:
    """The lens an OpenCTI ``has`` signal takes after its decision; any other signal keeps *lens* (pure)."""
    if provider != PROVIDER or not isinstance(evidence, dict) or evidence.get("stix_type") != HAS_STIX_TYPE:
        return lens
    return "world" if reason_code == UNRESOLVED_REASON else "inside"


async def relabel_has_lens(db: AsyncSession) -> dict[str, int]:
    """Every decided OpenCTI ``has`` signal set to :func:`settled_lens`; the counts moved each way. Commits."""
    reason = CtemSignal.decision["reason_code"].as_string()
    has = and_(
        CtemSignal.source_provider == PROVIDER,
        CtemSignal.evidence["stix_type"].as_string() == HAS_STIX_TYPE,
        CtemSignal.decision.isnot(None),
    )
    to_world = await db.execute(
        update(CtemSignal)
        .where(has, CtemSignal.lens == "inside", reason == UNRESOLVED_REASON)
        .values(lens="world")
        .execution_options(synchronize_session=False)
    )
    to_inside = await db.execute(
        update(CtemSignal)
        .where(has, CtemSignal.lens == "world", reason.isnot(None), reason != UNRESOLVED_REASON)
        .values(lens="inside")
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return {
        "to_world": int(getattr(to_world, "rowcount", 0) or 0),
        "to_inside": int(getattr(to_inside, "rowcount", 0) or 0),
    }


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM has lens repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done(counts: dict[str, int]) -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, f"{datetime.now(UTC).isoformat()} {counts}")
    except Exception as exc:
        logger.warning("CTEM has lens repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """:func:`relabel_has_lens` once per repair version, one replica at a time; logs the counts. Never raises."""
    from app.core.database import async_session

    totals = {"to_world": 0, "to_inside": 0}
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
                    totals = await relabel_has_lens(db)
                await _mark_upgrade_done(totals)
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6334 has lens repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM has lens repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "UPGRADE_REPAIR_VERSION",
    "relabel_has_lens",
    "run_upgrade_repair",
    "settled_lens",
]
