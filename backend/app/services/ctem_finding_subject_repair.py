# SPDX-License-Identifier: Apache-2.0

"""#4418: one-off repair of the OpenAEV finding signals whose subject was the finding id.

Before #4418 the OpenAEV listener recorded a ``finding_created`` signal with the subject
``openaev finding <id>`` on the asset axis, so a case it joined showed the finding id as an
affected asset and held a second exposure key ``<kind>:asset/openaev finding <id>`` next to the
real host's. This repair gives each such signal the asset its own evidence names
(:func:`~app.services.ctem_signal_listeners.finding_subject`: the finding's location, else the
host, IP or URL of its value) and, on the case it belongs to, replaces the pseudo key with the key
the signal now opens (dropped when the case already holds it). A signal whose evidence names no
asset keeps the finding id as its reference, which the case views never show as an asset; its
case key moves to ``<kind>:finding/<id>``. The dedupe key, state, decision and dates never change.

Idempotent: a second run finds nothing to change. Dry run by default (the counts, no write).
:func:`run_upgrade_repair` runs it once per build of :data:`UPGRADE_REPAIR_VERSION`, at boot, on
every organization (one replica at a time, under an advisory lock).
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: Rows one page reads; a call reads every page.
PAGE = 500
#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4418"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:finding-subject-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-finding-subject-repair"


def pseudo_case_keys(keys: list[str] | None, finding_id: str) -> list[str]:
    """The keys of *keys* that put *finding_id* on the asset axis (``<kind>:asset/openaev finding <id>``, pure)."""
    from app.services.ctem_signals import finding_ref_id

    wanted = finding_id.strip().lower()
    out: list[str] = []
    for key in keys or []:
        head, sep, subject = str(key).partition("/")
        if sep and head.endswith(":asset") and (finding_ref_id(subject) or "").lower() == wanted:
            out.append(key)
    return out


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def stored_asset_names(evidence: dict[str, Any]) -> list[str]:
    """The asset names of a stored finding evidence, the ones the live path passes as named (pure).

    The live listener takes the named assets of the finding's location before the host its value
    names (:func:`~app.services.ctem_signal_listeners.finding_subject`). The stored evidence keeps
    them in ``assets``, where an asset OpenAEV answered no name for is its id: an id is left out, so
    the repair picks the subject the live path picks. A ``computer`` or ``asset`` finding whose value
    is no host name also has that value in ``assets``, before the location's; the live path never
    passes it as named, so it is left out too (the stored value is cut at 300 characters).
    """
    values = evidence.get("assets")
    kind = str(evidence.get("finding_type") or "").strip().lower()
    own_value = str(evidence.get("finding_value") or "").strip() if kind in {"computer", "asset"} else ""
    out: list[str] = []
    for value in values if isinstance(values, list) else []:
        text_value = str(value or "").strip()
        if own_value and text_value[:300] == own_value:
            continue
        if text_value and not _UUID_RE.match(text_value) and text_value not in out:
            out.append(text_value)
    return out


def replaced_keys(keys: list[str] | None, stale: list[str], new: str) -> list[str]:
    """*keys* with every *stale* key gone and *new* in place of the first one, never twice (pure)."""
    out: list[str] = []
    for key in keys or []:
        if key in stale:
            key = new
        if key not in out:
            out.append(key)
    return out


async def repair_finding_subjects(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    dry_run: bool = True,
    page: int = PAGE,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Give the OpenAEV finding signals of *organization_id* their asset subject (#4418). The caller commits."""
    from app.services.ctem_case_loop import fix_of
    from app.services.ctem_signal_listeners import finding_subject
    from app.services.ctem_signals import FINDING_REF_PREFIX, finding_ref_id

    out: dict[str, Any] = {"dry_run": dry_run, "scanned": 0, "resubjected": 0, "no_asset": 0, "case_keys": 0}
    at = now or datetime.now(UTC)
    size = max(1, int(page))
    after: uuid.UUID | None = None
    while True:
        query = select(CtemSignal).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == "openaev",
            CtemSignal.subject_ref.ilike(f"{FINDING_REF_PREFIX}%"),
        )
        if after is not None:
            query = query.where(CtemSignal.id > after)
        rows = list((await db.execute(query.order_by(CtemSignal.id).limit(size))).scalars())
        for row in rows:
            finding = finding_ref_id(row.subject_ref)
            if not finding:
                continue
            out["scanned"] += 1
            evidence = row.evidence if isinstance(row.evidence, dict) else {}
            subject = finding_subject(evidence, stored_asset_names(evidence))
            if subject:
                out["resubjected"] += 1
            else:
                out["no_asset"] += 1
            case = await db.get(CtemCase, row.case_id) if row.case_id else None
            stale = pseudo_case_keys(case.keys if case else None, finding)
            if stale:
                out["case_keys"] += 1
            if dry_run:
                continue
            if subject:
                row.subject_ref = subject
                row.updated_at = at
            if case is not None and stale:
                case.keys = replaced_keys(case.keys, stale, fix_of(row).key)
        if not dry_run:
            await db.flush()
        if len(rows) < size:
            break
        after = rows[-1].id
    logger.info("CTEM #4418 finding subject repair: %s", out)
    return out


async def _upgrade_done() -> bool | None:
    """Whether the boot repair already ran for this version; ``None`` when Redis cannot say."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM finding subject repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM finding subject repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#4418: repair the finding subjects of every organization once per repair version, at boot.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_REPAIR_VERSION` is skipped. The repair is idempotent, so a marker Redis could not
    read only costs a scan that finds nothing. Never raises; answers the summed counts.
    """
    from app.core.database import async_session
    from app.models.organization import Organization

    totals: dict[str, int] = {"organizations": 0, "scanned": 0, "resubjected": 0, "no_asset": 0, "case_keys": 0}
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
                org_ids = list((await lock_db.execute(select(Organization.id))).scalars())
                for org_id in org_ids:
                    async with async_session() as db:
                        out = await repair_finding_subjects(db, org_id, dry_run=False)
                        await db.commit()
                    totals["organizations"] += 1
                    for name in ("scanned", "resubjected", "no_asset", "case_keys"):
                        totals[name] += int(out.get(name) or 0)
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4418 finding subject repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM finding subject repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = ["pseudo_case_keys", "repair_finding_subjects", "replaced_keys", "run_upgrade_repair", "stored_asset_names"]
