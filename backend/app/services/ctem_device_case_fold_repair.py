# SPDX-License-Identifier: Apache-2.0

"""#5572: the boot repair that folds the per-device patch cases of one CVE or fix, decisions included.

Before #5572 a side finding or a device signal could lose its CVE: one fix (an end-of-life runtime
removal) lived in one ``Patch <device>`` case per device, each with its own remediation card. S1 to S3
keep the CVE on new signals; this repair brings the open cases in line, once per
:data:`UPGRADE_REPAIR_VERSION`, at boot, with the rules of the #5558 decision repair
(``work_item_case_decision_fold.repair_case_decisions``):

1. **Fold.** Every vertical runs the duplicate sweep (``ctem_case_loop.merge_open_duplicates``): an open
   per-device patch case whose signals name one CVE (structured, or in the evidence text of a side
   finding recorded before S1) joins the open case of that CVE; one naming one fix joins the case of
   that fix. The most urgent severity and the earliest SLA win; members, history and tickets follow.
2. **Decisions.** The folded cases' open cards are cancelled by the platform (``_platform_cancel``,
   never a person's cancel); the survivor's open remediation card is superseded the same way and the
   loop is asked once to file one decision naming every member device
   (``ctem_case_loop.supersede_after_fold``). A card a person answered is never touched, and nobody's
   answer is given for them.
3. **Accepted risk.** A per-device case closed ``accepted_risk`` is never folded: its devices stay
   accepted, their signals stay on it, so the survivor's new card never names them. The survivor gets
   one note naming each such device.

4. **Below-bar survivors (#5606, version ``5606``).** A survivor an earlier sweep re-keyed on a CVE
   scoping placed below the bar is folded again onto its relevant CVE or its fix; single-CVE cases one
   named fix closes become one case of that fix. The sweep reads relevance itself, so the same pass
   does both.

Counts are logged. Idempotent: a folded case is gone, a second pass finds nothing. Recorded only when
no vertical failed, so the next boot continues.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem_cases import SYSTEM_ACTOR

logger = logging.getLogger(__name__)

#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "5606"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:device-case-fold-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-device-case-fold-repair"
#: The counts the repair answers, summed over verticals.
COUNTS: tuple[str, ...] = ("verticals", "merged", "superseded", "requested", "accepted_kept", "errors")
#: The note a survivor gets for a device whose own case is an accepted risk.
ACCEPTED_NOTE = (
    "Device {device} stays an accepted risk on case {case_id} (#5572): its case is not folded into this one "
    "and its device is never asked again here."
)


async def note_accepted_devices(db: AsyncSession, vertical: str, now: datetime) -> int:
    """Note on each open CVE case the devices whose own per-device case is an accepted risk; how many (#5572).

    The accepted case keeps its state, its devices and their signals: nothing moves. Only the note is
    written, so a reader of the CVE case sees the device and why it is not on the card.
    """
    from app.services import ctem_case_loop as loop

    accepted = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state == "accepted_risk", CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    accepted = [c for c in accepted if loop.is_device_patch_case(c)]
    if not accepted:
        return 0
    open_cases = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    by_key: dict[tuple[uuid.UUID, str], CtemCase] = {}
    for case in open_cases:
        for key in loop.join_keys(case):
            by_key.setdefault((case.organization_id, loop.canonical_key(key)), case)
    device_cves, device_fixes = await loop._device_patch_case_reads(db, accepted)
    noted = 0
    for case in accepted:
        cves = device_cves.get(case.id) or []
        keys = [f"patch:vulnerability/{cve.lower()}" for cve in cves]
        fix = device_fixes.get(case.id)
        if fix is not None:
            keys.append(fix.key)
        target = next((by_key[(case.organization_id, k)] for k in keys if (case.organization_id, k) in by_key), None)
        if target is None:
            continue
        devices = [k.removeprefix(loop.DEVICE_KEY_PREFIX) for k in case.keys or []]
        for device in devices:
            db.add(
                loop._event(
                    target.id,
                    SYSTEM_ACTOR,
                    "note",
                    now,
                    reason=ACCEPTED_NOTE.format(device=device, case_id=case.id),
                )
            )
            noted += 1
    return noted


async def repair_vertical(db: AsyncSession, vertical: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Fold the per-device patch cases of one vertical and note its accepted devices; the counts (#5572).

    The caller commits, then publishes ``out["pending"]``.
    """
    from app.services import ctem_case_loop as loop

    at = now or datetime.now(UTC)
    pending = loop.PendingEvents()
    counts: dict[str, int] = {}
    merged = await loop.merge_open_duplicates(db, vertical=vertical, events=pending, now=at, fold_counts=counts)
    accepted = await note_accepted_devices(db, vertical, at)
    await db.flush()
    return {
        "merged": merged,
        "superseded": counts.get("superseded", 0),
        "requested": counts.get("requested", 0),
        "accepted_kept": accepted,
        "pending": pending,
    }


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM #5572 device case fold repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM #5572 device case fold repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#5572: fold the per-device patch cases of every vertical, once per version; never raises.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_REPAIR_VERSION` is skipped. Each vertical commits on its own and publishes its case
    events. Recorded only when no vertical failed. Answers the summed counts.
    """
    from app.core.database import async_session
    from app.services import ctem_case_loop as loop

    totals: dict[str, int] = dict.fromkeys(COUNTS, 0)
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
                verticals = sorted(
                    {v for v in (await lock_db.execute(select(CtemCase.vertical).distinct())).scalars() if v}
                )
                for vertical in verticals:
                    try:
                        async with async_session() as db:
                            out = await repair_vertical(db, vertical)
                            pending = out.pop("pending", None)
                            await db.commit()
                        await loop.publish_pending(pending)
                    except Exception as exc:  # one vertical never stops the pass
                        totals["errors"] += 1
                        logger.warning(
                            "CTEM #5572 device case fold repair of %s failed: %s",
                            vertical,
                            format_exception_message(exc),
                        )
                        continue
                    totals["verticals"] += 1
                    for name in ("merged", "superseded", "requested", "accepted_kept"):
                        totals[name] += int(out.get(name) or 0)
                if not totals["errors"]:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #5572 device case fold repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM #5572 device case fold repair at upgrade not run: %s", format_exception_message(exc))
    return totals
