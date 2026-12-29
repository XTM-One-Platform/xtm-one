# SPDX-License-Identifier: Apache-2.0

"""#6301: one-off fold of the (CVE, product family) ``has`` signals into one signal per CVE.

Before #6311 an OpenCTI software ``has`` relationship was keyed ``CVE|family`` (#3162), so a vendor
listing one Software per hardware SKU made one signal per SKU for one CVE (127 for one CVE on a
production tenant). #6311 keys a new delivery on the CVE alone and makes every further product a
sighting; this repair folds the signals recorded before it the same way: per recorder and CVE, the
``CVE|family`` signals merge into the CVE's signal (the one keyed on the CVE alone, else the oldest
of the group, re-keyed): evidence merged (:func:`~app.services.ctem.signals.signals.merge_evidence`, every
product kept in ``software`` with its total, the versions kept and counted), ``seen_count`` summed,
``first_seen_at`` / ``last_seen_at`` widened.

Nothing a person or a case holds is touched (Sam's decision on #6301, 20 Dec 2026): a signal in a
case, in ``case_opened`` or dismissed by a person is never merged away nor re-keyed, so the case
issue rows (one per member signal) are left as they are. A merged signal that is free (not in a case,
not dismissed) is decided again on its merged products (#6309: a relationship is decided on its own
software alone): it goes back to ``new`` due at once on the new-signal recheck clock, so the next
drain pass decides it with its reads.

Dry run by default: it answers the counts and writes nothing. It pages through the signals in the
order of the unique index (keyset on ``(recorded_by, dedupe_key)``) and looks each CVE key up in the
whole table, so a CVE signal on another page is merged into, never collided with. Idempotent: a
folded group leaves no ``CVE|family`` key behind, so a second run finds only the held rows.
:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, at boot, on every
organization (one replica at a time, under an advisory lock); the marker is written only when every
organization was repaired.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, literal, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The key prefix of an OpenCTI relationship signal; ``CVE|family`` after it is the key before #6311.
KEY_PREFIX = "new_vulnerability:opencti:"
#: Rows one page reads; a call reads every page, in the order of uq_ctem_signals_org_recorder_dedupe.
REPAIR_SCAN_LIMIT = 2000
#: CVE keys looked up per query.
TARGET_LOOKUP_BATCH = 500
#: The states this repair may merge away; anything else (``case_opened``) stays as it is.
MERGEABLE_STATES: frozenset[str] = frozenset({"new", "confirmed", "to_validate", "watchlist", "discarded"})
#: The reason code of a signal a person dismissed (``ctem_scope_gate_store.DISMISSED_CODE``).
_DISMISSED = "dismissed_by_user"
UPGRADE_REPAIR_VERSION = "6301"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:has-cve-key-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-has-cve-key-repair"
#: An attempt recorded for this long keeps a restarted worker from starting the scan again (#5703).
UPGRADE_ATTEMPT_KEY = f"ctem:has-cve-key-repair:{UPGRADE_REPAIR_VERSION}:attempt"
UPGRADE_RETRY_SECONDS = 6 * 3600


def cve_key(dedupe_key: str | None) -> str | None:
    """The key #6311 gives a ``CVE|family`` signal (the CVE alone); ``None`` for any other key (pure)."""
    from app.services.ctem.signals.signals import default_dedupe_key

    key = str(dedupe_key or "")
    if not key.startswith(KEY_PREFIX) or "|" not in key:
        return None
    subject = key[len(KEY_PREFIX) :].partition("|")[0].strip()
    if not subject:
        return None
    return default_dedupe_key("new_vulnerability", "opencti", subject, "", "")


def _movable(row: CtemSignal) -> bool:
    """Free to merge away: not in a case, not ``case_opened``, not dismissed by a person."""
    reason = (row.decision or {}).get("reason_code") if isinstance(row.decision, dict) else None
    return row.state in MERGEABLE_STATES and row.case_id is None and reason != _DISMISSED


async def _count_family_keys(db: AsyncSession, organization_id: uuid.UUID) -> int:
    return int(
        await db.scalar(
            select(func.count(CtemSignal.id)).where(
                CtemSignal.organization_id == organization_id,
                CtemSignal.dedupe_key.like(f"{KEY_PREFIX}%|%"),
            )
        )
        or 0
    )


async def repair_has_cve_keys(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    dry_run: bool = True,
    limit: int = REPAIR_SCAN_LIMIT,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fold the ``CVE|family`` signals of *organization_id* into one per CVE; dry run unless told. The caller commits.

    Answers ``scanned`` (``CVE|family`` rows read), ``groups`` (CVEs folded), ``merged`` (rows merged away),
    ``renamed`` (groups whose oldest row took the CVE key), ``kept_held`` (rows a case or a person holds),
    ``requeued`` (merged signals sent back to ``new`` to be decided again) and ``family_keys_after``.
    """
    from app.services.ctem.scoping.scope_gate_store import UNDECIDED_GRACE
    from app.services.ctem.signals.signals import merge_evidence

    page = max(1, int(limit))
    scope = (
        CtemSignal.organization_id == organization_id,
        CtemSignal.dedupe_key.like(f"{KEY_PREFIX}%|%"),
    )
    groups: dict[tuple[str, str], list[CtemSignal]] = defaultdict(list)
    scanned = 0
    after: tuple[str, str] | None = None
    while True:
        query = select(CtemSignal).where(*scope)
        if after is not None:
            bound = tuple_(
                literal(after[0], CtemSignal.recorded_by.type), literal(after[1], CtemSignal.dedupe_key.type)
            )
            query = query.where(tuple_(CtemSignal.recorded_by, CtemSignal.dedupe_key) > bound)
        rows = list(
            (await db.execute(query.order_by(CtemSignal.recorded_by, CtemSignal.dedupe_key).limit(page))).scalars()
        )
        scanned += len(rows)
        for row in rows:
            new = cve_key(row.dedupe_key)
            if new:
                groups[(row.recorded_by, new)].append(row)
        if len(rows) < page:
            break
        after = (rows[-1].recorded_by, rows[-1].dedupe_key)
    # The CVE signal a group merges into may sit anywhere: read it from the table, per recorder.
    by_key: dict[tuple[str, str], CtemSignal] = {}
    wanted_by: dict[str, set[str]] = defaultdict(set)
    for recorder, new in groups:
        wanted_by[recorder].add(new)
    for recorder, keys in sorted(wanted_by.items()):
        wanted = sorted(keys)
        for start in range(0, len(wanted), TARGET_LOOKUP_BATCH):
            found = await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.recorded_by == recorder,
                    CtemSignal.dedupe_key.in_(wanted[start : start + TARGET_LOOKUP_BATCH]),
                )
            )
            by_key.update({(r.recorded_by, r.dedupe_key): r for r in found.scalars()})
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "scanned": scanned,
        "groups": 0,
        "merged": 0,
        "renamed": 0,
        "kept_held": 0,
        "requeued": 0,
    }
    at = now or datetime.now(UTC)
    for (recorder, new), split in sorted(groups.items()):
        target = by_key.get((recorder, new))
        movable = sorted((r for r in split if _movable(r)), key=lambda r: (r.first_seen_at or at, str(r.id)))
        out["kept_held"] += len(split) - len(movable)
        if not movable:
            continue
        renamed = False
        if target is None:
            target, movable, renamed = movable[0], movable[1:], True
        out["groups"] += 1
        out["merged"] += len(movable)
        out["renamed"] += int(renamed)
        requeue = bool(movable) and _movable(target)
        out["requeued"] += int(requeue)
        if dry_run:
            continue
        evidence = dict(target.evidence or {})
        seen = int(target.seen_count or 1)
        first, last = target.first_seen_at, target.last_seen_at
        for sibling in movable:
            # The products of every sibling join ``software`` (relationship evidence, #6311), versions counted.
            evidence = merge_evidence(evidence, dict(sibling.evidence or {}))
            seen += int(sibling.seen_count or 1)
            first = min(first, sibling.first_seen_at) if first and sibling.first_seen_at else first
            last = max(last, sibling.last_seen_at) if last and sibling.last_seen_at else last
        if movable:
            await db.execute(
                delete(CtemSignal)
                .where(CtemSignal.id.in_([s.id for s in movable]))
                .execution_options(synchronize_session=False)
            )
            # The deleted rows' keys are free before the target takes the CVE key.
            await db.flush()
        target.evidence = evidence
        target.seen_count = seen
        target.first_seen_at, target.last_seen_at = first, last
        target.dedupe_key = new
        target.updated_at = at
        if requeue:
            # #6309: decided again on its merged products by the next new-signal drain pass, due at once.
            target.state = "new"
            target.decision = None
            target.gate_attempted_at = at - UNDECIDED_GRACE
        await db.flush()
    out["family_keys_after"] = out["kept_held"] if dry_run else await _count_family_keys(db, organization_id)
    logger.info("CTEM #6301 has CVE key repair: %s", out)
    return out


async def _upgrade_done() -> bool | None:
    """Whether the boot repair already ran for this version; ``None`` when Redis cannot say."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM has CVE key repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM has CVE key repair: marker not written (%s)", format_exception_message(exc))


async def _claim_attempt() -> bool:
    """Record this attempt; False when one was recorded within :data:`UPGRADE_RETRY_SECONDS` (True when unreadable)."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        taken = await client.set(UPGRADE_ATTEMPT_KEY, datetime.now(UTC).isoformat(), nx=True, ex=UPGRADE_RETRY_SECONDS)
        return bool(taken)
    except Exception as exc:
        logger.warning("CTEM has CVE key repair: attempt not recorded (%s)", format_exception_message(exc))
        return True


async def run_upgrade_repair() -> dict[str, int]:
    """#6301: fold the ``CVE|family`` signals of every organization once per repair version, at boot.

    One replica at a time (a session advisory lock), on the maintenance engine; the dry run is logged
    first, then the fold, one organization per transaction. An organization whose repair fails is
    logged and the next one runs; the marker is written only when every organization was repaired.
    Never raises; answers the summed counts.
    """
    from app.core.database import maintenance_session as async_session
    from app.models.organization import Organization

    names = ("groups", "merged", "renamed", "kept_held", "requeued")
    totals: dict[str, int] = {"organizations": 0, **dict.fromkeys(names, 0)}
    try:
        if await _upgrade_done():
            return totals
        if not await _claim_attempt():
            logger.info("CTEM has CVE key repair %s: attempted recently, not started again", UPGRADE_REPAIR_VERSION)
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                org_ids = list((await lock_db.execute(select(Organization.id))).scalars())
                failed = 0
                for org_id in org_ids:
                    try:
                        async with async_session() as db:
                            before = await _count_family_keys(db, org_id)
                            if not before:
                                totals["organizations"] += 1
                                continue
                            await repair_has_cve_keys(db, org_id, dry_run=True)
                            out = await repair_has_cve_keys(db, org_id, dry_run=False)
                            await db.commit()
                    except Exception as exc:
                        failed += 1
                        logger.error(
                            "CTEM has CVE key repair %s failed on organization %s: %s",
                            UPGRADE_REPAIR_VERSION,
                            org_id,
                            format_exception_message(exc),
                        )
                        continue
                    totals["organizations"] += 1
                    # The before / after count of each organization, visible at boot.
                    logger.info(
                        "CTEM has CVE key repair %s on organization %s: CVE|family signals %s -> %s, "
                        "groups=%s merged=%s requeued=%s",
                        UPGRADE_REPAIR_VERSION,
                        org_id,
                        before,
                        out.get("family_keys_after"),
                        out.get("groups"),
                        out.get("merged"),
                        out.get("requeued"),
                    )
                    for name in names:
                        totals[name] += int(out.get(name) or 0)
                if not failed:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6301 has CVE key repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM has CVE key repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = ["UPGRADE_REPAIR_VERSION", "cve_key", "repair_has_cve_keys", "run_upgrade_repair"]
