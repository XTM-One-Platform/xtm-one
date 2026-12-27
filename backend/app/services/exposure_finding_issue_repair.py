# SPDX-License-Identifier: Apache-2.0

"""#6859: rebuild, once at upgrade, the exposure findings another flaw of the same package or file overwrote.

Before #6859 two flaws of one package without a CVE shared one finding, and the last one delivered replaced the
other. A source read whole sends every flaw again, and its next read rebuilds them. A source that only delivers does
not: its overwritten flaws are read here in the signals still kept, which hold each one with its evidence.

For each signal of a delivering source, on an asset that has findings only deliveries wrote:

- its flaw has no finding: one is written, open, unless the source is known to have closed it;
- its finding has a former key: it takes its new one, keeping its id, its state and its first sighting.

The asset is :func:`ctem_signal_listeners.finding_asset`, the rule of the deliveries: a signal it answers no asset for
writes nothing. A flaw whose signal was purged cannot be rebuilt: the next delivery of the source writes it.

Bounded: :data:`BATCH` signals per transaction, the next one read after the last id. Safe to run again: a flaw that has
its finding is left as it is. :func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one
replica at a time (an advisory lock), with a Redis marker (``ctem_upgrade_repairs``).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

UPGRADE_REPAIR_VERSION = "6859.1"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:finding-issue-rebuild:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-finding-issue-rebuild"
#: Signals read, and their findings written, per transaction.
BATCH = 500
#: The source kinds of a finding a delivery wrote (``ctem_signal_listeners.note_event``).
DELIVERED_KINDS: tuple[str, ...] = ("listener", "pir_playbook")


async def rebuild_batch(db: AsyncSession, after: uuid.UUID | None) -> tuple[uuid.UUID | None, dict[str, int]]:
    """Rebuild the findings of the next :data:`BATCH` signals after the id *after*: ``(last id read, counts)``.

    The last id is ``None`` once every signal was read. The caller commits.
    """
    from app.models.ctem_signal import CtemSignal as S
    from app.models.exposure_finding import ExposureFinding as F
    from app.services import exposure_finding_issues, exposure_findings
    from app.services.ctem_case_issue_fold import CLOSED_AT_SOURCE
    from app.services.ctem_signal_listeners import finding_asset
    from app.services.ctem_signals import INTEGRATION_EVIDENCE

    counts = {"signals": 0, "rebuilt": 0, "rekeyed": 0, "no_asset": 0}
    delivered = select(F.id).where(
        F.organization_id == S.organization_id,
        F.source_provider == func.lower(S.source_provider),
        F.source_kind.in_(DELIVERED_KINDS),
    )
    wanted = [
        S.trigger_path.in_(tuple(exposure_findings.PATH_KINDS)),
        S.source_external_id.is_not(None),
        delivered.exists(),
    ]
    if after is not None:
        wanted.append(S.id > after)
    signals = (await db.execute(select(S).where(*wanted).order_by(S.id).limit(BATCH))).scalars().all()
    if not signals:
        return None, counts
    counts["signals"] = len(signals)
    last = signals[-1].id

    read: list[tuple[Any, dict[str, Any], exposure_findings.FindingRow]] = []
    for signal in signals:
        fields = {
            "external_id": signal.source_external_id,
            "ref": signal.subject_ref,
            "label": signal.subject_label,
            "evidence": signal.evidence if isinstance(signal.evidence, dict) else {},
        }
        asset = finding_asset(fields, signal.subject_kind)
        row = (
            exposure_findings.from_signal_fields(fields, asset_key=asset, trigger_path=signal.trigger_path)
            if asset
            else None
        )
        if row is None:
            counts["no_asset"] += 1
        else:
            read.append((signal, fields, row))
    if not read:
        return last, counts

    stored = (
        await db.execute(
            select(
                F.organization_id,
                F.source_provider,
                F.integration_id,
                F.asset_key,
                F.finding_key,
                F.external_id,
                F.other_issues,
                F.source_kind,
                F.state,
                F.description,
            ).where(
                F.organization_id.in_({s.organization_id for s, _fields, _row in read}),
                or_(
                    F.asset_key.in_({row.asset_key for _s, _fields, row in read}),
                    exposure_finding_issues.names_issue(row.external_id for _s, _fields, row in read),
                ),
            )
        )
    ).all()
    by_asset: dict[tuple[Any, str, str], list[Any]] = {}
    by_issue: dict[tuple[Any, str, str], Any] = {}
    for found in stored:
        by_asset.setdefault((found.organization_id, found.source_provider, found.asset_key), []).append(found)
        for issue_id in exposure_finding_issues.issue_ids(found):
            by_issue[(found.organization_id, found.source_provider, issue_id)] = found

    for signal, fields, row in read:
        provider = exposure_findings.provider_key(signal.source_provider)
        beside = by_asset.get((signal.organization_id, provider, row.asset_key), [])
        if not beside or any(found.source_kind not in DELIVERED_KINDS for found in beside):
            continue  # no finding was ever kept there, or a whole read sends every flaw again
        own = by_issue.get((signal.organization_id, provider, row.external_id))
        if own is not None and (own.asset_key != row.asset_key or own.finding_key == row.finding_key):
            continue
        known = {found.integration_id for found in beside}
        evidence: dict[str, Any] = fields["evidence"]
        named = str(evidence.get(INTEGRATION_EVIDENCE) or "").lower()[:64]
        integration_id = own.integration_id if own is not None else named if named in known else min(known)
        if own is not None and own.state != "open":
            await exposure_finding_issues.place(
                db,
                [row],
                organization_id=signal.organization_id,
                provider=provider,
                integration_id=integration_id,
                asset_key=row.asset_key,
                whole=False,
                now=datetime.now(UTC),
            )
            counts["rekeyed"] += 1
            continue
        decision = signal.decision if isinstance(signal.decision, dict) else {}
        if own is None and decision.get(CLOSED_AT_SOURCE):
            continue
        if own is not None and own.description:
            row = replace(row, description=own.description)
        done = await exposure_findings.record(
            db,
            organization_id=signal.organization_id,
            provider=provider,
            source_kind=beside[0].source_kind,
            integration_id=integration_id,
            rows={row.asset_key: [row]},
            close_gone=False,
            now=signal.last_seen_at,
        )
        if not done.written:
            continue
        counts["rebuilt" if own is None else "rekeyed"] += 1
        await db.execute(
            update(F)
            .where(
                F.organization_id == signal.organization_id,
                F.source_provider == provider,
                F.integration_id == integration_id,
                F.asset_key == row.asset_key,
                F.finding_key == row.finding_key,
            )
            .values(first_seen_at=func.least(F.first_seen_at, signal.first_seen_at))
            .execution_options(synchronize_session=False)
        )
    return last, counts


async def rebuild(session_factory: Any) -> dict[str, int]:
    """Every batch, each committed in a transaction of its own; the summed counts."""
    totals = {"signals": 0, "rebuilt": 0, "rekeyed": 0, "no_asset": 0}
    after: uuid.UUID | None = None
    while True:
        async with session_factory() as db:
            after, counts = await rebuild_batch(db, after)
            await db.commit()
        for name, count in counts.items():
            totals[name] += count
        if after is None:
            return totals


async def run_upgrade_repair() -> dict[str, int]:
    """:func:`rebuild` once per repair version, one replica at a time. Never raises."""
    from app.core.database import async_session
    from app.core.redis import redis_client

    totals: dict[str, int] = {}
    try:
        client: Any = await redis_client()
        if await client.exists(UPGRADE_MARKER_KEY):
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                totals = await rebuild(async_session)
                await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("exposure findings rebuilt from the kept signals (#6859): %s", totals)
    except Exception as exc:
        logger.error("exposure findings not rebuilt from the kept signals: %s", format_exception_message(exc))
    return totals
