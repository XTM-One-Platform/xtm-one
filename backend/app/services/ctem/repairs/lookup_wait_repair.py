# SPDX-License-Identifier: Apache-2.0

"""#6237 / #6236: the signals a build before #6237 gave up on or decided without their OpenCTI read, back to ``new``.

Before #6237 a signal whose OpenCTI software read did not answer was decided ``to_validate`` (Unmatched) with an
``incomplete`` record, retried six times, then marked ``lookup_retry: exhausted`` and never read again ("OpenCTI
software not read, retries stopped"); a re-sighting decided on cached reads counted an attempt too (#6236), so a
signal seen often reached the cap within an hour. The #6207 age bound also decided old ``new`` rows on what the
session held. Now a signal whose read did not answer stays ``new`` and is retried on a capped backoff until a read
answers (``ctem_scope_gate_store.waiting_for_opencti``).

This repair moves back to ``new``, waiting for OpenCTI and due at once, every ``to_validate`` signal whose decision
is incomplete or exhausted, or decided by an older build with a failed lookup, and every row the #6207 age bound
decided (``recheck_aged``) with an incomplete record. A signal a person dismissed or a decision without a failed read
is never touched. Idempotent: a moved row is ``new`` and no longer selected. Bounded per run by :data:`REPAIR_BATCH`
rows a transaction; it walks the whole table.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a time (an advisory
lock), with a Redis marker (``ctem_upgrade_repairs``), and logs the count reset.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6237"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:lookup-wait-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-lookup-wait-repair"
#: Rows one transaction moves.
REPAIR_BATCH = 500

#: The lookups of a build before #2542 that say an OpenCTI read failed (``ctem_scope_gate_store.LOOKUP_FAILURES``).
_FAILURES = ("OpenCTI did not answer", "no OpenCTI access")


def _waiting_clause() -> Any:
    """The ``to_validate`` rows whose decision waits for an OpenCTI read (incomplete, exhausted or an older failure)."""
    decision = CtemSignal.decision
    return and_(
        CtemSignal.state == "to_validate",
        or_(
            decision["incomplete"].as_boolean().is_(True),
            decision["lookup_retry"].as_string() == "exhausted",
            and_(
                decision["incomplete"].as_boolean().is_(None),
                decision["reason_code"].as_string() == "subject_unresolved",
                or_(
                    decision[("reconcile", "threat_lookup")].as_string().in_(_FAILURES),
                    decision[("reconcile", "cve_lookup")].as_string().in_(_FAILURES),
                ),
            ),
        ),
    )


def requeued(previous: Any, at: datetime) -> dict[str, Any]:
    """The pending record a moved row keeps: waiting for OpenCTI since its first failed decision, due now."""
    from app.services.ctem.scoping import scope_gate_store as store

    record: dict[str, Any] = previous if isinstance(previous, dict) else {}
    found = record.get("reconcile")
    reconcile: dict[str, Any] = found if isinstance(found, dict) else {}
    since = record.get("decided_at") if isinstance(record.get("decided_at"), str) else None
    return {
        "incomplete": True,
        "waiting_for": store.WAITING_FOR_OPENCTI,
        "waiting_since": since or at.isoformat(),
        "lookup_attempts": 1,
        "attempted_at": at.isoformat(),
        "retry_at": at.isoformat(),
        "reconcile": {key: reconcile.get(key) for key in ("cve_lookup", "threat_lookup", "fix_lookup")},
        "requeued_by": UPGRADE_REPAIR_VERSION,
    }


async def requeue_waiting(db: AsyncSession, *, now: datetime | None = None, batch: int = REPAIR_BATCH) -> int:
    """Move every waiting row back to ``new`` (:func:`requeued`), *batch* a commit; how many moved."""
    from app.services.ctem.scoping import scope_gate_store as store

    at = now or datetime.now(UTC)
    moved = 0
    while True:
        rows = list(
            (
                await db.execute(select(CtemSignal).where(_waiting_clause()).order_by(CtemSignal.id).limit(batch))
            ).scalars()
        )
        if not rows:
            return moved
        for row in rows:
            row.decision = requeued(row.decision, at)
            row.state = "new"
            # Due at once on the new-signal recheck clock: the next drain pass reads it.
            row.gate_attempted_at = at - store.UNDECIDED_GRACE
        await db.commit()
        moved += len(rows)


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM lookup wait repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done(moved: int) -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, f"{datetime.now(UTC).isoformat()} moved={moved}")
    except Exception as exc:
        logger.warning("CTEM lookup wait repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """:func:`requeue_waiting` once per repair version, one replica at a time; logs the count. Never raises."""
    from app.core.database import async_session

    totals = {"signals_requeued": 0}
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
                    totals["signals_requeued"] = await requeue_waiting(db)
                await _mark_upgrade_done(totals["signals_requeued"])
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6237 lookup wait repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM lookup wait repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "UPGRADE_REPAIR_VERSION",
    "requeue_waiting",
    "requeued",
    "run_upgrade_repair",
]
