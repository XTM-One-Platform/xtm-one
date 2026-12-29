# SPDX-License-Identifier: Apache-2.0

"""#4282: one-off merge of the (CVE, product family) signals a version range split.

Before #4282, ``_name_part`` cut ``Windows Server 2019 10.0.17763.0 (<10.0.17763.9487)``
inside the bracket, so ``software_family`` kept the build and one CVE held one signal per
Windows build (17 where #3162 intends one per family). This repair recomputes the family of
every OpenCTI ``(CVE, family)`` signal, groups the siblings that now share a key and merges
each group into one signal: evidence merged (``merge_evidence``, the versions kept and
counted), ``seen_count`` summed, ``first_seen_at`` / ``last_seen_at`` widened. Nothing a
person or a case holds is touched: a signal in a case, in ``case_opened`` or dismissed is
left as it is and its group is merged around it only when it is the target.

#4367: the same repair merges the siblings a commit id (``linux bbe7bd72...``), a range bound that is
one (``linux 42f0d3d8aa (<c741433faa)``) or a placeholder version (``libexpat 0``) split, since
``software_family`` drops them now; a sibling whose key held the version and whose evidence named no
``software_versions`` gives its key's family as its version, so no version is lost in the merge.
#4438: the siblings a servicing branch (``microsoft sql server 2022 (gdr)``) or an architecture
(``... 2022 for x64-based systems (cu28)``) split are merged the same way.
#4549: so are the siblings a Windows release id (``windows 10 version 1607``), an installation type
(``windows server 2016 (server core installation)``) or an edition phrase split.
#5677: so are the siblings a build tag split (``ggml llama.cpp b3309 (b3309)``).
:func:`run_upgrade_repair` runs it once per build of :data:`UPGRADE_REPAIR_VERSION`, at boot, on every
organization (one replica at a time, under an advisory lock).

Dry run by default: it answers the counts and writes nothing. One call covers every row: it
pages through the signals in the order of the unique index (:data:`REPAIR_SCAN_LIMIT` rows per page,
keyset on ``(recorded_by, dedupe_key)``, #5677), keeps only the rows whose key changes, and looks
each corrected key up in the whole table, so a family signal on another page is merged into, never
collided with.
At boot, an organization whose repair fails is logged and the next one runs; the marker is written
only when every organization was repaired, so the next boot tries again (#5677).
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, literal, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The key prefix of an OpenCTI (CVE, product family) signal (#3162).
KEY_PREFIX = "new_vulnerability:opencti:"
#: Rows one page reads; a call reads every page. #5677: a page of 20,000 rows sorted on ``dedupe_key``
#: alone (no index serves that order) hit the statement timeout on a large tenant; pages of 2,000 now
#: follow the unique index ``(organization_id, recorded_by, dedupe_key)``.
REPAIR_SCAN_LIMIT = 2000
#: Corrected keys looked up per query.
TARGET_LOOKUP_BATCH = 500
#: The states this repair may merge away; anything else (``case_opened``) stays as it is.
MERGEABLE_STATES: frozenset[str] = frozenset({"new", "confirmed", "to_validate", "watchlist", "discarded"})
#: #4367: the family rules the boot repair last ran for; a new rule bumps it so the next boot merges again.
#: #4438: servicing branches (``(gdr)``, ``(cu28)``) and architecture phrases left the family.
#: #4549: Windows release ids after ``version``, installation types and edition phrases left the family.
#: #5677: build tags (``b3309``) and a token repeated in brackets (``b3309 (b3309)``) left the family.
UPGRADE_REPAIR_VERSION = "5677"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:family-key-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-family-key-repair"
#: #5703: the Redis key that records a boot repair was ATTEMPTED for this version, kept for
#: :data:`UPGRADE_RETRY_SECONDS`: a worker restarted in that window (an OOMKilled loop) never starts
#: the scan again; a failed attempt is retried after the window, not at every start.
UPGRADE_ATTEMPT_KEY = f"ctem:family-key-repair:{UPGRADE_REPAIR_VERSION}:attempt"
UPGRADE_RETRY_SECONDS = 6 * 3600


def corrected_key(row: CtemSignal) -> str | None:
    """The dedupe key #4282 and #4367 give *row*, ``None`` when it is not a (CVE, family) key or did not change."""
    from app.services.ctem.assets.primary_assets import software_family
    from app.services.ctem.signals.signals import SOFTWARE_VERSIONS_EVIDENCE, default_dedupe_key

    key = str(row.dedupe_key or "")
    if not key.startswith(KEY_PREFIX) or "|" not in key:
        return None
    subject, _, family = key[len(KEY_PREFIX) :].partition("|")
    versions = (row.evidence or {}).get(SOFTWARE_VERSIONS_EVIDENCE) or []
    source = next((str(v) for v in versions if isinstance(v, str) and v.strip()), "")
    fixed = software_family(source) if source else software_family(family.rstrip(" ([,;"))
    if not fixed or not subject:
        return None
    new = default_dedupe_key("new_vulnerability", "opencti", f"{subject}|{fixed}", "", "")
    return new if new != key else None


def _with_versions(row: CtemSignal) -> dict[str, Any]:
    """*row*'s evidence, its key's family named as its version when the evidence names none (#4367).

    Before #4367 a reference whose version was a commit id kept it in the family (``linux bbe7bd72...``),
    so the listener recorded no ``software_versions``: the key is then the only place the version is.
    """
    from app.services.ctem.signals.signals import SOFTWARE_VERSIONS_EVIDENCE

    evidence = dict(row.evidence or {})
    if evidence.get(SOFTWARE_VERSIONS_EVIDENCE):
        return evidence
    family = str(row.dedupe_key or "").partition("|")[2].strip()
    if family:
        evidence[SOFTWARE_VERSIONS_EVIDENCE] = [family[:200]]
    return evidence


def _movable(row: CtemSignal) -> bool:
    reason = (row.decision or {}).get("reason_code") if isinstance(row.decision, dict) else None
    return row.state in MERGEABLE_STATES and row.case_id is None and reason != "dismissed_by_user"


async def repair_split_family_keys(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    dry_run: bool = True,
    limit: int = REPAIR_SCAN_LIMIT,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Merge the sibling signals a range suffix split (#4282); dry run unless told. The caller commits."""
    from app.services.ctem.signals.signals import merge_evidence

    page = max(1, int(limit))
    scope = (
        CtemSignal.organization_id == organization_id,
        CtemSignal.trigger_path == "new_vulnerability",
        CtemSignal.source_provider == "opencti",
        CtemSignal.dedupe_key.like(f"{KEY_PREFIX}%|%"),
    )
    groups: dict[tuple[str, str], list[CtemSignal]] = defaultdict(list)
    scanned = 0
    after: tuple[str, str] | None = None
    while True:
        query = select(CtemSignal).where(*scope)
        if after is not None:
            last = tuple_(literal(after[0], CtemSignal.recorded_by.type), literal(after[1], CtemSignal.dedupe_key.type))
            query = query.where(tuple_(CtemSignal.recorded_by, CtemSignal.dedupe_key) > last)
        # #5677: the order of uq_ctem_signals_org_recorder_dedupe, unique within the organization.
        order = (CtemSignal.recorded_by, CtemSignal.dedupe_key)
        rows = list((await db.execute(query.order_by(*order).limit(page))).scalars())
        scanned += len(rows)
        for row in rows:
            new = corrected_key(row)
            if new:
                groups[(row.recorded_by, new)].append(row)
        if len(rows) < page:
            break
        after = (rows[-1].recorded_by, rows[-1].dedupe_key)
    # The family signal a group merges into may sit on any page: read it from the table.
    # #5677: per recorder, so the lookup is served by uq_ctem_signals_org_recorder_dedupe.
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
    }
    at = now or datetime.now(UTC)
    for (recorder, new), split in groups.items():
        target = by_key.get((recorder, new))
        movable = [r for r in split if _movable(r)]
        out["kept_held"] += len(split) - len(movable)
        if not movable:
            continue
        renamed = False
        if target is None:
            target, movable, renamed = movable[0], movable[1:], True
        if not movable and not renamed:
            continue
        out["groups"] += 1
        out["merged"] += len(movable)
        out["renamed"] += int(renamed)
        if dry_run:
            continue
        evidence = _with_versions(target) if target.dedupe_key != new else dict(target.evidence or {})
        seen = int(target.seen_count or 1)
        first, last = target.first_seen_at, target.last_seen_at
        for sibling in movable:
            evidence = merge_evidence(evidence, _with_versions(sibling))
            seen += int(sibling.seen_count or 1)
            first = min(first, sibling.first_seen_at) if first and sibling.first_seen_at else first
            last = max(last, sibling.last_seen_at) if last and sibling.last_seen_at else last
        if movable:
            await db.execute(
                delete(CtemSignal)
                .where(CtemSignal.id.in_([s.id for s in movable]))
                .execution_options(synchronize_session=False)
            )
        # The family the corrected key names, never a split one a sibling carried.
        evidence["software"] = [new.rpartition("|")[2]]
        target.evidence = evidence
        target.seen_count = seen
        target.first_seen_at, target.last_seen_at = first, last
        target.dedupe_key = new
        target.updated_at = at
        await db.flush()
    logger.info("CTEM #4282 family key repair: %s", out)
    return out


async def _upgrade_done() -> bool | None:
    """Whether the boot repair already ran for this version; ``None`` when Redis cannot say."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM family key repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM family key repair: marker not written (%s)", format_exception_message(exc))


async def _claim_attempt() -> bool:
    """Record this attempt; False when one was recorded within :data:`UPGRADE_RETRY_SECONDS`.

    An unreadable Redis answers True: the advisory lock still keeps one replica at a time.
    """
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        taken = await client.set(UPGRADE_ATTEMPT_KEY, datetime.now(UTC).isoformat(), nx=True, ex=UPGRADE_RETRY_SECONDS)
        return bool(taken)
    except Exception as exc:
        logger.warning("CTEM family key repair: attempt not recorded (%s)", format_exception_message(exc))
        return True


async def run_upgrade_repair() -> dict[str, int]:
    """#4367: merge the split family signals of every organization once per repair version, at boot.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_REPAIR_VERSION` is skipped. The repair is idempotent, so a marker Redis could not
    read only costs a scan that finds nothing. Signals in a case, in ``case_opened`` or dismissed by a
    person are never merged away (:func:`_movable`). Never raises; answers the summed counts.

    #5703: it runs on the maintenance engine (``maintenance_session``, no pool), never on the pool the
    worker's jobs and runs wait on, so a pool timeout no longer fails it; and an attempt is recorded
    (:func:`_claim_attempt`): a worker restarted while it is recorded skips it instead of starting the
    whole scan again at every start.
    """
    from app.core.database import maintenance_session as async_session
    from app.models.organization import Organization

    totals: dict[str, int] = {"organizations": 0, "groups": 0, "merged": 0, "renamed": 0, "kept_held": 0}
    try:
        if await _upgrade_done():
            return totals
        if not await _claim_attempt():
            logger.info(
                "CTEM family key repair %s: attempted within the last %d s, not started again at this start",
                UPGRADE_REPAIR_VERSION,
                UPGRADE_RETRY_SECONDS,
            )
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
                            out = await repair_split_family_keys(db, org_id, dry_run=False)
                            await db.commit()
                    except Exception as exc:
                        # #5677: one organization's failure never stops the others nor marks the run done.
                        failed += 1
                        logger.error(
                            "CTEM family key repair %s failed on organization %s: %s",
                            UPGRADE_REPAIR_VERSION,
                            org_id,
                            format_exception_message(exc),
                        )
                        continue
                    totals["organizations"] += 1
                    if out.get("groups"):
                        # #4549: the effect of each repair on an organization's backlog, visible at boot.
                        logger.info(
                            "CTEM family key repair %s on organization %s: groups=%s merged=%s",
                            UPGRADE_REPAIR_VERSION,
                            org_id,
                            out.get("groups"),
                            out.get("merged"),
                        )
                    for name in ("groups", "merged", "renamed", "kept_held"):
                        totals[name] += int(out.get(name) or 0)
                if not failed:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4367 family key repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM family key repair at upgrade not run: %s", format_exception_message(exc))
    return totals
