# SPDX-License-Identifier: Apache-2.0

"""Whether the source of an inventory record looked for it, so its silence says the asset is gone (#7327).

A record's age proves an absence only when its sync read the source again and did not find it. A sync that is off,
late, failed or that runs once says nothing of today, and a finding or a signal the same source gave on the same
asset since is a sighting of its own.

:func:`withheld` is the rule of the inventory evaluation (``cases/inventory_staleness.py``), :func:`never_looked` the
one that takes back a signal raised while nobody looked (``cases/case_rescope.py``).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal
from app.services import exposure_findings
from app.services.inventory import sync as inventory_sync

#: Why a sync does not say what its source holds today.
FAILED, ONCE, OFF, LATE = "failed", "once", "off", "late"
REASONS: tuple[str, ...] = (FAILED, ONCE, OFF, LATE)
#: The trigger paths whose signals say an asset or its sensor is silent: never a sighting of it.
SILENCE_PATHS: tuple[str, ...] = ("stale_asset", "blind_spot", "control_decay")
#: Names one read of the signals asks for at most.
_NAMES = 500


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def failed(sync: Any) -> bool:
    """A sync whose last run failed or that stopped by itself."""
    result = sync.last_result if isinstance(sync.last_result, dict) else {}
    return bool(sync.paused_reason or result.get("error"))


def unread(sync: Any, now: datetime) -> str:
    """Why *sync* does not say what its source holds at *now*: one of :data:`REASONS`, or empty (pure)."""
    if failed(sync):
        return FAILED
    if sync.frequency == inventory_sync.ONCE:
        return ONCE
    if not sync.enabled:
        return OFF
    return "" if inventory_sync.awaited_since(sync, now) else LATE


def withheld(sync: Any, seen: datetime, now: datetime) -> str:
    """Why a record of *sync* last seen at *seen* is not judged at *now*: one of :data:`REASONS`, or empty (pure).

    A run that started before the record was last seen has not looked for it since.
    """
    why = unread(sync, now)
    if why:
        return why
    look = inventory_sync.awaited_since(sync, now)
    return LATE if look is None or look <= _utc(seen) else ""


def never_looked(sync: Any, raised_at: datetime) -> bool:
    """Whether nobody had looked when a signal was raised at *raised_at* on a record of *sync*, nor since (pure).

    Judged at that date, so a sync switched off or late after a good read never takes back what the read proved. A
    failed sync says nothing either way: the signal stays.
    """
    if sync.frequency == inventory_sync.ONCE:
        return True
    if failed(sync):
        return False
    finished = sync.last_run_at
    if finished is None:
        return True
    raised_at = _utc(raised_at)
    return _utc(finished) <= raised_at and inventory_sync.awaited_since(sync, raised_at) is None


@dataclass(frozen=True)
class Looks:
    """What the re-scope of an unseen record reads: its syncs, and its sightings in findings and signals."""

    syncs: Mapping[str, Any] = field(default_factory=dict)
    sightings: Mapping[str, datetime] = field(default_factory=dict)


async def sightings(
    db: AsyncSession, organization_id: uuid.UUID, records: Iterable[Any], *, since: datetime
) -> dict[str, datetime]:
    """Per record id of *records*, when its own source last gave a finding or a signal on its asset since *since*.

    A finding is matched on the inventory asset, a signal on the asset's name; both on the source. A finding its
    source stopped listing (held, #6632) is no sighting. A record no sync wrote is left out, as before #7327.
    """
    records = [r for r in records if r.sync_id]
    if not records:
        return {}
    from app.models.exposure_finding import ExposureFinding as F

    by_asset: dict[tuple[str, Any], list[str]] = defaultdict(list)
    by_name: dict[tuple[str, str], list[str]] = defaultdict(list)
    for record in records:
        for provider in exposure_findings.provider_keys([record.source]):
            if getattr(record, "asset_id", None):
                by_asset[provider, record.asset_id].append(str(record.id))
            by_name[provider, str(record.name).lower()].append(str(record.id))
    out: dict[str, datetime] = {}

    def _keep(ids: list[str], at: datetime) -> None:
        for record_id in ids:
            out[record_id] = max(_utc(at), out.get(record_id, _utc(at)))

    if by_asset:
        found = await db.execute(
            select(F.source_provider, F.asset_id, func.max(F.last_seen_at))
            .where(
                F.organization_id == organization_id,
                F.asset_id.in_({asset for _p, asset in by_asset}),
                F.source_provider.in_({p for p, _a in by_asset}),
                F.last_seen_at >= since,
                F.held_at.is_(None),
            )
            .group_by(F.source_provider, F.asset_id)
        )
        for provider, asset_id, at in found.all():
            _keep(by_asset.get((provider, asset_id), []), at)
    names = sorted({name for _p, name in by_name})
    ref = func.lower(CtemSignal.subject_ref)
    for start in range(0, len(names), _NAMES):
        given: Any = await db.execute(
            select(CtemSignal.source_provider, ref, func.max(CtemSignal.last_seen_at))
            .where(
                CtemSignal.organization_id == organization_id,
                CtemSignal.subject_kind == "asset",
                ref.in_(names[start : start + _NAMES]),
                CtemSignal.source_provider.in_({p for p, _n in by_name}),
                CtemSignal.trigger_path.not_in(SILENCE_PATHS),
                CtemSignal.last_seen_at >= since,
            )
            .group_by(CtemSignal.source_provider, ref)
        )
        for source, name, named_at in given.all():
            _keep(by_name.get((source, str(name)), []), named_at)
    return out


async def read(db: AsyncSession, organization_id: uuid.UUID, records: Iterable[Any], *, since: datetime) -> Looks:
    """The :class:`Looks` of *records*; nothing is read when there is none."""
    from app.models.organization_profile import OrganizationContextSync

    records = list(records)
    if not records:
        return Looks()
    syncs = (await db.execute(select(OrganizationContextSync))).scalars()
    return Looks({str(s.id): s for s in syncs}, await sightings(db, organization_id, records, since=since))
