# SPDX-License-Identifier: Apache-2.0

"""#6328: move out of each open upgrade case, once at upgrade, the members whose asset does not run its product.

Before #6329 and #6331 an ``upgrade:<vendor>/<product>`` case was joined on the fix key alone, and a
one-word ``name`` hop (``cc`` inside ``siemens desigo_cc 10.0``) counted as a proven asset: a source-code
repository sharing a KEV CVE with Windows joined a Windows cumulative-update case. The join is fixed for
new signals; this repair cleans the members already stored.

Per open, non-demo upgrade case whose running assets the inventory reads
(``ctem_case_versions.running_asset_names``), a ``signal`` member whose signal names assets
(``case_join.signal_member_assets``, else every asset a chain hop reached) none of which runs the
product (``case_join.runs_none_of``) is moved out: its member row and its member history rows go,
its signal is released (no case, state ``new``, no decision) for the scope gate to decide again with
the rules of today (#6309), and one ``note`` on the case names the moved members. Doubt never moves:
a dependency signal, a signal naming no asset, a case whose running assets cannot be read, and a case
every member of which would leave (nothing is emptied) stay as they are. Nothing a person wrote is
touched; a pinned moved member is unpinned.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION` for every organization, on
one replica at a time (an advisory lock), dry run first, and logs the before / after member counts of
each organization. Idempotent: a moved member is no longer a member.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, cast, delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The member source of a signal (``case_link.SIGNAL_SOURCE``).
SIGNAL_SOURCE = "signal"
#: The history kinds about one member that go with a moved member.
MEMBER_EVENT_KINDS: tuple[str, ...] = ("signal", "issue_closed", "issue_reopened")
#: The note written on a case its wrong members left.
MOVED_REASON = "moved out (#6328): {count} member(s) whose asset does not run {product}"
UPGRADE_REPAIR_VERSION = "6328"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:upgrade-member-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-upgrade-member-repair"


async def _member_count(db: AsyncSession, organization_id: uuid.UUID) -> int:
    """The signal members of the organization's open upgrade cases."""
    count = await db.scalar(
        select(func.count(CtemCaseIssue.id))
        .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
        .where(
            CtemCase.organization_id == organization_id,
            CtemCase.remediation_kind == "upgrade",
            CtemCase.state.in_(OPEN_STATES),
            CtemCaseIssue.source == SIGNAL_SOURCE,
        )
    )
    return int(count or 0)


async def move_out_non_running_members(
    db: AsyncSession, organization_id: uuid.UUID, *, dry_run: bool = True, now: datetime | None = None
) -> dict[str, Any]:
    """Move the members of *organization_id*'s open upgrade cases that do not run the product out; dry run unless told.

    Answers ``cases`` (cases a member left), ``members_moved``, ``cases_kept_whole`` (every member
    would leave: nothing moved), ``members_before`` / ``members_after`` and ``released`` (the signal
    ids released, for the scope gate). The caller commits, then decides the released signals.
    """
    from app.services.ctem.assets.case_versions import running_asset_names
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events
    from app.services.ctem.scoping import case_join

    now = now or datetime.now(UTC)
    before = await _member_count(db, organization_id)
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "cases": 0,
        "members_moved": 0,
        "cases_kept_whole": 0,
        "members_before": before,
        "released": [],
    }
    cases = list(
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.organization_id == organization_id,
                    CtemCase.remediation_kind == "upgrade",
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.demo.is_(False),
                )
                .order_by(CtemCase.id)
            )
        ).scalars()
    )
    for case in cases:
        found = (
            await db.execute(
                select(CtemCaseIssue, CtemSignal).join(
                    CtemSignal,
                    (CtemCaseIssue.case_id == case.id)
                    & (CtemCaseIssue.source == SIGNAL_SOURCE)
                    & (CtemCaseIssue.external_id == cast(CtemSignal.id, String)),
                )
            )
        ).all()
        if not found:
            continue
        running = await running_asset_names(db, case)
        if not running:
            continue
        wrong = [(issue, signal) for issue, signal in found if case_join.runs_none_of(signal, running, reached=True)]
        if not wrong:
            continue
        if len(wrong) == len(found):
            out["cases_kept_whole"] += 1
            logger.info("CTEM #6328 repair: case %s kept whole, every member would leave", case.id)
            continue
        out["cases"] += 1
        out["members_moved"] += len(wrong)
        out["released"] += [signal.id for _, signal in wrong]
        if dry_run:
            continue
        gone = [f"{SIGNAL_SOURCE}:{issue.external_id}" for issue, _ in wrong]
        await db.execute(
            delete(CtemCaseEvent)
            .where(
                CtemCaseEvent.case_id == case.id,
                CtemCaseEvent.kind.in_(MEMBER_EVENT_KINDS),
                CtemCaseEvent.issue.in_(gone),
            )
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            delete(CtemCaseIssue)
            .where(CtemCaseIssue.id.in_([issue.id for issue, _ in wrong]))
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            update(CtemSignal)
            .where(CtemSignal.id.in_([signal.id for _, signal in wrong]), CtemSignal.case_id == case.id)
            .values(case_id=None, state="new", decision=None, updated_at=now, gate_attempted_at=now)
            .execution_options(synchronize_session=False)
        )
        if set(case.pinned_issues or []) & set(gone):
            case.pinned_issues = [p for p in case.pinned_issues if p not in gone]
        product = case.product_label or str((case.keys or [""])[0])
        db.add(
            case_events.case_event(
                case.id,
                SYSTEM_ACTOR,
                "note",
                now,
                reason=MOVED_REASON.format(count=len(wrong), product=product)[:300],
                evidence=", ".join(gone)[:4000],
            )
        )
        await db.flush()
    out["members_after"] = before - out["members_moved"] if dry_run else await _member_count(db, organization_id)
    logger.info(
        "CTEM #6328 upgrade member repair on organization %s: %s",
        organization_id,
        {k: v for k, v in out.items() if k != "released"},
    )
    return out


async def _upgrade_done() -> bool | None:
    """Whether the boot repair already ran for this version; ``None`` when Redis cannot say."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM #6328 repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM #6328 repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#6328: :func:`move_out_non_running_members` for every organization once per repair version. Never raises.

    One replica at a time (a session advisory lock), on the maintenance engine; the dry run is logged
    first, then the move, one organization per transaction, with the before / after member counts.
    The released signals are decided again by the scope gate after each commit. The marker is written
    only when every organization was repaired; answers the summed counts.
    """
    from app.core.database import maintenance_session as async_session
    from app.models.organization import Organization
    from app.services.ctem.cases.case_delete import decide_released

    names = ("cases", "members_moved", "cases_kept_whole")
    totals: dict[str, int] = {"organizations": 0, **dict.fromkeys(names, 0)}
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
                failed = 0
                for org_id in org_ids:
                    try:
                        async with async_session() as db:
                            await move_out_non_running_members(db, org_id, dry_run=True)
                            out = await move_out_non_running_members(db, org_id, dry_run=False)
                            await db.commit()
                    except Exception as exc:
                        failed += 1
                        logger.error(
                            "CTEM #6328 upgrade member repair failed on organization %s: %s",
                            org_id,
                            format_exception_message(exc),
                        )
                        continue
                    totals["organizations"] += 1
                    if out["released"]:
                        logger.info(
                            "CTEM #6328 upgrade member repair on organization %s: members %s -> %s, cases=%s",
                            org_id,
                            out["members_before"],
                            out["members_after"],
                            out["cases"],
                        )
                        await decide_released(list(out["released"]), sessions=async_session)
                    for name in names:
                        totals[name] += int(out.get(name) or 0)
                if not failed:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6328 upgrade member repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM #6328 upgrade member repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "UPGRADE_REPAIR_VERSION",
    "move_out_non_running_members",
    "run_upgrade_repair",
]
