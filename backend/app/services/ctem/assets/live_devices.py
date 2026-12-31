# SPDX-License-Identifier: Apache-2.0

"""The device records seen within the staleness threshold (#5625, #6627)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import computers

logger = logging.getLogger(__name__)


#: The default age past which an asset unseen by its source is stale (``attack_surface.stale_after_days``, #7459).
DEFAULT_STALE_DAYS = 30


async def stale_after_days(db: AsyncSession, organization_id: uuid.UUID) -> int:
    """The organization's ``attack_surface.stale_after_days``; the default when its profile cannot be read."""
    from app.services.organization import profile as org_context

    try:
        _version, profile = await org_context.current_profile(db, organization_id)
        surface = getattr(profile, "attack_surface", None)
        return int(getattr(surface, "stale_after_days", DEFAULT_STALE_DAYS) or DEFAULT_STALE_DAYS)
    except Exception:  # a profile that cannot be read keeps the default
        logger.info("CTEM staleness threshold: profile unavailable", exc_info=True)
        return DEFAULT_STALE_DAYS


async def stale_since(db: AsyncSession, organization_id: uuid.UUID) -> datetime:
    """The date before which an asset no source has seen is stale today (#7459)."""
    return datetime.now(UTC) - timedelta(days=await stale_after_days(db, organization_id))


@dataclass(frozen=True)
class LiveRecord:
    """Another record of the same device seen within the threshold (#5625)."""

    id: Any
    source: str
    last_seen_at: datetime
    #: Whether it replaced the record it is answered for (#6627): that one is history, however old this one is.
    replaces: bool = False


def device_key(record: Any) -> str:
    """The normalised ``device_id`` *record* carries (its ``fields``), or ``""`` when it names none (#5625)."""
    from app.services.inventory.asset_identity import NO_DEVICE_IDS, normalize_identifier

    fields = getattr(record, "fields", None)
    value = fields.get("device_id") if isinstance(fields, dict) else None
    key = normalize_identifier("device_id", value) if isinstance(value, str) else ""
    return "" if key in NO_DEVICE_IDS else key


def live_twin(record: Any, live: Mapping[str, LiveRecord] | None, limit: datetime) -> LiveRecord | None:
    """The live record of *record*'s device, other than *record*, seen at or after *limit*, else ``None`` (pure).

    A record its EDR replaced (#6627) answers the current one whatever its date: only the current one can be stale.
    """
    if not live:
        return None
    current = live.get(f"record:{getattr(record, 'id', '')}")
    if current is not None and current.replaces:
        return current
    key = device_key(record)
    twin = (live.get(key) if key else None) or current
    if twin is None or str(twin.id) == str(getattr(record, "id", "")):
        return None
    seen = twin.last_seen_at if twin.last_seen_at.tzinfo else twin.last_seen_at.replace(tzinfo=UTC)
    return twin if seen >= limit else None


async def _replaced_by(db: AsyncSession, organization_id: uuid.UUID, records: list[Any]) -> dict[str, LiveRecord]:
    """Per ``record:<id>`` of the *records* a later one replaced (#6627), the newest current EDR record of its asset."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.asset_identity import EDR_SOURCES
    from app.services.inventory.asset_store import replaced_clause

    ids = [r.id for r in records if getattr(r, "asset_id", None)]
    if not ids:
        return {}
    replaced = replaced_clause(Rec.asset_id, Rec.source, Rec.external_id)
    asset_of = {
        record_id: asset_id
        for record_id, asset_id in (
            await db.execute(
                select(Rec.id, Rec.asset_id).where(Rec.organization_id == organization_id, Rec.id.in_(ids), replaced)
            )
        ).all()
    }
    if not asset_of:
        return {}
    newest: dict[Any, LiveRecord] = {}
    rows = await db.execute(
        select(Rec.asset_id, Rec.id, Rec.source, Rec.last_seen_at)
        .where(
            Rec.organization_id == organization_id,
            Rec.asset_id.in_(set(asset_of.values())),
            Rec.source.in_(EDR_SOURCES),
            Rec.last_seen_at.is_not(None),
            ~replaced,
        )
        .order_by(Rec.last_seen_at)
    )
    for asset_id, record_id, source, seen in rows.all():
        newest[asset_id] = LiveRecord(id=record_id, source=str(source or ""), last_seen_at=seen, replaces=True)
    return {f"record:{rid}": newest[asset_id] for rid, asset_id in asset_of.items() if asset_id in newest}


async def _live_by_own_id(
    db: AsyncSession, organization_id: uuid.UUID, records: list[Any], *, since: datetime
) -> dict[str, LiveRecord]:
    """Per ``record:<id>`` of the *records* on an asset with an unknown device id (#7442), its newest record since *since*.

    The source of one of its records answered that record's own id as the device id, so the records of the computer
    share no device id: the asset the inventory joined them in says they are one, and that id says which other assets
    hold a copy of the record (#7449), as :func:`~app.services.ctem.assets.computers.assets_by_own_id` answers.
    """
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec

    asset_of = {r.id: r.asset_id for r in records if getattr(r, "asset_id", None)}
    if not asset_of:
        return {}
    computer = await computers.assets_by_own_id(db, organization_id, asset_of.values())
    listed = sorted({asset_id for held in computer.values() for asset_id in held})
    newest: dict[Any, LiveRecord] = {}
    for start in range(0, len(listed), 500):
        rows = await db.execute(
            select(Rec.asset_id, Rec.id, Rec.source, Rec.last_seen_at)
            .where(
                Rec.organization_id == organization_id,
                Rec.asset_id.in_(listed[start : start + 500]),
                Rec.last_seen_at >= since,
            )
            .order_by(Rec.last_seen_at, Rec.id)
        )
        for asset_id, record_id, source, seen in rows.all():
            if seen is not None:
                newest[asset_id] = LiveRecord(id=record_id, source=str(source or ""), last_seen_at=seen)
    out: dict[str, LiveRecord] = {}
    for record_id, asset_id in asset_of.items():
        live = [newest[a] for a in computer.get(asset_id, ()) if a in newest]
        if live:
            out[f"record:{record_id}"] = max(live, key=lambda found: (found.last_seen_at, str(found.id)))
    return out


async def live_devices(
    db: AsyncSession, organization_id: uuid.UUID, records: Iterable[Any], *, since: datetime
) -> dict[str, LiveRecord]:
    """Per device id of *records*, the newest record of the organization carrying it seen since *since* (#5625).

    Read through the indexed identity keys (``organization_asset_identifiers``, kind ``device_id``),
    any source. A record another one replaced (#6627) also has, under ``record:<id>``, the current record of its
    asset, and one whose asset has an unknown device id (#7442) the newest record of its computer, a copy the
    inventory keeps on another asset included (#7449). No record: no read.
    """
    records = list(records)
    out: dict[str, LiveRecord] = await _live_by_own_id(db, organization_id, records, since=since)
    out |= await _replaced_by(db, organization_id, records)
    keys = sorted({k for k in (device_key(r) for r in records) if k})
    if not keys:
        return out
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec

    for start in range(0, len(keys), 500):
        rows = await db.execute(
            select(Ident.value, Rec.id, Rec.source, Rec.last_seen_at)
            .join(Rec, Rec.id == Ident.record_id)
            .where(
                Ident.organization_id == organization_id,
                Ident.kind == "device_id",
                Ident.value.in_(keys[start : start + 500]),
                Rec.organization_id == organization_id,
                Rec.last_seen_at >= since,
            )
        )
        for value, record_id, source, seen in rows.all():
            if seen is None:
                continue
            best = out.get(value)
            if best is None or seen > best.last_seen_at:
                out[value] = LiveRecord(id=record_id, source=str(source or ""), last_seen_at=seen)
    return out
