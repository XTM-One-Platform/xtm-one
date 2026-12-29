# SPDX-License-Identifier: Apache-2.0

"""#6263: once at upgrade, the CVE an analyst mapped a case's advisory id to is recorded on the case.

Before #6263 nothing could put a CVE on a case opened from a signal that names its finding by a vendor
advisory id (``AIKIDO-...``, ``GHSA-...``): the relevance analyst named the CVE in its answer and the
case kept ``cve_ids: []``, so its header showed no CVSS, KEV or EPSS. Since #6263 the analyst's
``relevance.mapped_cves`` and ``update_ctem_case`` ``cves`` record it as a ``cve_record`` event.

This repair reads the open cases whose ``relevance`` events hold ``mapped_cves`` and records each CVE
not already recorded on the case (:func:`mapped_cves.record_mapped_cves`), once: a CVE already
recorded is never written again, so a second run writes nothing. Only an explicit mapping is read,
never a CVE named in prose or a name match (``name_match_cves`` links a threat, not an advisory).

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a time (an
advisory lock), with a Redis marker (``ctem_upgrade_repairs``).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6263"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:mapped-cve-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-mapped-cve-repair"
#: Cases one run reads at most.
MAX_CASES = 20_000
REPAIR_REASON = "CVEs the relevance analyst mapped the case's advisory id to, recorded at upgrade (#6263)"


def relevance_mappings(evidence: str | None) -> list[dict[str, str]]:
    """The ``mapped_cves`` a stored relevance record holds, checked; ``[]`` when none or unreadable (pure)."""
    from app.services.ctem.cases import cases as rules
    from app.services.ctem.cases import cve_mappings

    try:
        record = json.loads(evidence or "")
    except (TypeError, ValueError):
        return []
    mapped = record.get("mapped_cves") if isinstance(record, dict) else None
    if not mapped:
        return []
    try:
        return cve_mappings.cve_mappings(mapped, "relevance.mapped_cves")
    except rules.CaseRuleError:
        return []


async def repair(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """Record the analyst's mapped CVEs on the open cases that lack them; the counts and the verticals
    of the cases written (their cached views to drop). The caller commits."""
    from app.models.ctem_case import CLOSED_STATES, CtemCase, CtemCaseEvent
    from app.services.ctem.cases import mapped_cves
    from app.services.ctem.scoping import case_relevance

    now = now or datetime.now(UTC)
    totals = {"cases": 0, "recorded": 0, "cves": 0}
    verticals: set[str] = set()
    case_ids = list(
        (
            await db.execute(
                select(CtemCaseEvent.case_id)
                .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
                .where(
                    CtemCaseEvent.kind == case_relevance.RELEVANCE_KIND,
                    CtemCaseEvent.evidence.contains('"mapped_cves"'),
                    CtemCase.state.not_in(sorted(CLOSED_STATES)),
                )
                .distinct()
                .limit(MAX_CASES)
            )
        ).scalars()
    )
    for case_id in case_ids:
        case = await db.get(CtemCase, case_id)
        if case is None:
            continue
        history = list(
            (await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id).order_by(CtemCaseEvent.at)))
            .scalars()
            .all()
        )
        mappings: list[dict[str, str]] = []
        for event in history:
            if event.kind == case_relevance.RELEVANCE_KIND:
                mappings.extend(relevance_mappings(event.evidence))
        if not mappings:
            continue
        totals["cases"] += 1
        written = mapped_cves.record_mapped_cves(
            db, case, mappings, actor=None, history=history, now=now, reason=REPAIR_REASON
        )
        if written:
            totals["recorded"] += 1
            totals["cves"] += len(written)
            verticals.add(str(getattr(case, "vertical", None) or "cyber"))
    out: dict[str, Any] = {**totals, "verticals": sorted(verticals)}
    return out


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM mapped CVE repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM mapped CVE repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, Any]:
    """#6263: :func:`repair`, once per repair version, one replica at a time; the views dropped after."""
    from app.core.database import async_session

    totals: dict[str, Any] = {"cases": 0, "recorded": 0, "cves": 0, "verticals": []}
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
                if totals["recorded"]:
                    from app.services.ctem.cases.view_generation import forget_all_views

                    for vertical in totals["verticals"]:
                        await forget_all_views(vertical)
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6263 mapped CVE repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM mapped CVE repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = ["UPGRADE_REPAIR_VERSION", "relevance_mappings", "repair", "run_upgrade_repair"]
