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

Dry run by default: it answers the counts and writes nothing. Bounded per call
(:data:`REPAIR_SCAN_LIMIT` rows read); a call that reached it answers ``more`` and is run again.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The key prefix of an OpenCTI (CVE, product family) signal (#3162).
KEY_PREFIX = "new_vulnerability:opencti:"
#: Rows one call reads at most.
REPAIR_SCAN_LIMIT = 20000
#: The states this repair may merge away; anything else (``case_opened``) stays as it is.
MERGEABLE_STATES: frozenset[str] = frozenset({"new", "confirmed", "to_validate", "watchlist", "discarded"})


def corrected_key(row: CtemSignal) -> str | None:
    """The dedupe key #4282 gives *row*, ``None`` when it is not a (CVE, family) key or did not change."""
    from app.services.ctem_primary_assets import software_family
    from app.services.ctem_signals import SOFTWARE_VERSIONS_EVIDENCE, default_dedupe_key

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
    from app.services.ctem_signals import merge_evidence

    rows = list(
        (
            await db.execute(
                select(CtemSignal)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.trigger_path == "new_vulnerability",
                    CtemSignal.source_provider == "opencti",
                    CtemSignal.dedupe_key.like(f"{KEY_PREFIX}%|%"),
                )
                .order_by(CtemSignal.first_seen_at, CtemSignal.id)
                .limit(max(1, int(limit)) + 1)
            )
        ).scalars()
    )
    more = len(rows) > limit
    rows = rows[:limit]
    by_key = {(r.recorded_by, r.dedupe_key): r for r in rows}
    groups: dict[tuple[str, str], list[CtemSignal]] = defaultdict(list)
    for row in rows:
        new = corrected_key(row)
        if new:
            groups[(row.recorded_by, new)].append(row)
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "scanned": len(rows),
        "groups": 0,
        "merged": 0,
        "renamed": 0,
        "kept_held": 0,
        "more": more,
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
        evidence = dict(target.evidence or {})
        seen = int(target.seen_count or 1)
        first, last = target.first_seen_at, target.last_seen_at
        for sibling in movable:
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
