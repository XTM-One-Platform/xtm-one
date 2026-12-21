# SPDX-License-Identifier: Apache-2.0

"""#6238: once at upgrade, the signals an agent recorded under a free-text source move to its integration's key.

Before #6238 the agent tools (``record_ctem_signal(s)``, ``update_ctem_case`` ``side_findings``) stored
whatever an agent wrote as the source: its own name and run ("threat relevance analyst run 07d90532"),
the read it made ("organization inventory (microsoft defender ...)"), a case label (``ctem-case``,
``ctem-control-reading``), a product name cut at 40 characters ("microsoft intun"). The Source filter of
the Signals page listed each of them as a source.

This repair reads the signals an agent wrote (``recorded_via`` ``tool``, an ``recorded_by_agent_id``, or a
source of the side-finding labels), never one an API caller or a webhook source recorded: their free-text
source is theirs and stays. Each source naming no integration key is stored under the key it names
(:func:`ctem_signals.signal_source_key`, a cut name read too), else the integration a control reading
says it read (``evidence.source_read``), else ``xtm_one``; the text written moves to
``evidence.source_written``. The dedupe key is never touched, so nothing is counted twice and a later
sighting lands on the same row. Idempotent: a stored key leaves the selection. A dry run (the plan, one
count per before and after value) is logged before the write.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a time (an
advisory lock), with a Redis marker (``ctem_upgrade_repairs``).
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6238"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:signal-source-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-signal-source-repair"
#: Signals one run rewrites at most.
MAX_SIGNALS = 50_000
#: The side-finding labels an agent's case write stored as a source before #6238.
SIDE_FINDING_LABELS: frozenset[str] = frozenset({"ctem-case", "ctem-control-reading"})


def repaired_source(value: str | None, evidence: Any) -> tuple[str, str] | None:
    """The ``(source, text written)`` an agent's stored source becomes; ``None`` when it is a key (pure)."""
    from app.services import ctem_signals as signals

    stored = " ".join(str(value or "").split()).lower()
    if not stored:
        return None
    key = signals.signal_source_key(stored, cut=True)
    if key == stored:
        return None
    read = str((evidence or {}).get("source_read") or "") if isinstance(evidence, dict) else ""
    source = key or signals.signal_source_key(read) or "xtm_one"
    if len(source) > signals.SOURCE_MAX_CHARS:
        source = source.split(signals.PROVIDER_SEPARATOR)[0]
    return source, str(value or "")[:300]


def _agent_written() -> Any:
    from app.models.ctem_signal import CtemSignal

    return (
        CtemSignal.recorded_via != "api",
        CtemSignal.source_provider != "webhook",
        or_(
            CtemSignal.recorded_via == "tool",
            CtemSignal.recorded_by_agent_id.is_not(None),
            CtemSignal.source_provider.in_(sorted(SIDE_FINDING_LABELS)),
        ),
    )


async def plan(db: AsyncSession) -> tuple[list[tuple[Any, str, str]], Counter[tuple[str, str]]]:
    """The agent-written signals to move and the count per (before, after) source. Reads only."""
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_signals as signals

    keys = sorted(signals.signal_source_keys())
    values = (
        await db.execute(
            select(CtemSignal.source_provider)
            .where(*_agent_written(), CtemSignal.source_provider.not_in(keys))
            .distinct()
        )
    ).scalars()
    candidates = [v for v in values if v and signals.signal_source_key(str(v), cut=True) != str(v)]
    moves: list[tuple[Any, str, str]] = []
    counts: Counter[tuple[str, str]] = Counter()
    if not candidates:
        return moves, counts
    rows = (
        await db.execute(
            select(CtemSignal)
            .where(*_agent_written(), CtemSignal.source_provider.in_(candidates))
            .order_by(CtemSignal.created_at)
            .limit(MAX_SIGNALS)
        )
    ).scalars()
    for row in rows:
        target = repaired_source(row.source_provider, row.evidence)
        if target is None:
            continue
        moves.append((row, target[0], target[1]))
        counts[(str(row.source_provider), target[0])] += 1
    return moves, counts


async def repair(db: AsyncSession, *, dry_run: bool = False) -> dict[str, int]:
    """Move the agent-written free-text sources to their keys; the counts. The caller commits."""
    from app.services import ctem_signals as signals

    moves, counts = await plan(db)
    for (before, after), n in sorted(counts.items()):
        logger.info(
            "CTEM #6238 signal source repair%s: %r -> %s (%d)", " (dry run)" if dry_run else "", before, after, n
        )
    totals = {"sources_before": len({b for b, _a in counts}), "signals": len(moves), "moved": 0}
    if dry_run:
        return totals
    for row, source, written in moves:
        evidence = dict(row.evidence or {})
        evidence.setdefault(signals.SOURCE_WRITTEN_EVIDENCE, written)
        row.evidence = evidence
        row.source_provider = source
        totals["moved"] += 1
    return totals


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM signal source repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM signal source repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#6238: the dry run logged, then :func:`repair`, once per repair version, one replica at a time."""
    from app.core.database import async_session

    totals: dict[str, int] = {"sources_before": 0, "signals": 0, "moved": 0}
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
                    await repair(db, dry_run=True)
                    totals = await repair(db)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6238 signal source repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM signal source repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = ["UPGRADE_REPAIR_VERSION", "plan", "repair", "repaired_source", "run_upgrade_repair"]
