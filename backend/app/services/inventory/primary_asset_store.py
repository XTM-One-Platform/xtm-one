# SPDX-License-Identifier: Apache-2.0

"""The store of primary assets: the profile's ``primary_assets`` read from and written to the entity tables (#5263 S2).

``models/inventory_primary_assets.py`` holds one merged primary asset per name and one record per
source; ``services/inventory/primary_assets.py`` is the merge rule. This module is the only reader
and writer of those tables for the profile list (``services/inventory/entries.py`` routes the
``primary_assets`` field here; ``inventory_entries`` no longer holds primary assets):

- read (:func:`stored_rows`): each primary asset, in its list order, as one profile row: its merged
  fields, its ``sources`` and the provenance (``source``, ``external_id``, ``sync_id``) of its lead
  record (the first hand record, else the first record);
- write (:func:`write_rows`, planned by the pure :func:`plan_write`): a saved list of rows. A row
  the store already serves as it is changes nothing (a module's record never takes the merged
  values a hand record gave it); a changed row becomes the record of its own ``(source,
  external_id)`` on the primary asset of that address, else of its name; a new name is a new
  primary asset; a primary asset the list no longer names is deleted with its records.

Nothing here knows a source by name.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.models.inventory_primary_assets import (InventoryPrimaryAsset,
                                                 InventoryPrimaryAssetRecord)
from app.services.inventory.primary_assets import (MERGED_FIELDS,
                                                   MergedPrimaryAsset,
                                                   SourceRecord, name_key)
from app.services.organization.profile import is_platform_source
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The profile list the store holds.
FIELD = "primary_assets"
#: The served fields a saved row is compared on: a row equal to its served row on these is unchanged.
COMPARED_FIELDS: tuple[str, ...] = ("name", *MERGED_FIELDS)


@dataclass
class StoredAsset:
    """One primary asset as stored: its id (``None`` before its insert), name, place and records."""

    id: uuid.UUID | None
    name: str
    records: list[SourceRecord] = field(default_factory=list)
    position: int = 0

    @property
    def key(self) -> str:
        return name_key(self.name)


def lead_record(records: Iterable[SourceRecord]) -> SourceRecord | None:
    """The record whose provenance a primary asset is served with: the first hand record, else the first."""
    records = list(records)
    for record in records:
        if not is_platform_source(record.source):
            return record
    return records[0] if records else None


def served_row(asset: StoredAsset) -> dict[str, Any]:
    """*asset* as the profile serves it: merged fields, ``sources`` and its lead record's provenance."""
    row = MergedPrimaryAsset(name=asset.name, records=list(asset.records)).as_row()
    lead = lead_record(asset.records)
    row["source"] = lead.source if lead else "manual"
    row["external_id"] = lead.external_id if lead else ""
    row["sync_id"] = lead.sync_id if lead else ""
    # Each source's id, so a reader of a module's id finds it whichever record leads the provenance.
    ids: dict[str, str] = {}
    for record in asset.records:
        if record.external_id:
            ids.setdefault(record.source, record.external_id)
    row["external_ids"] = ids
    return row


def _compared(row: Mapping[str, Any]) -> tuple[Any, ...]:
    criticality = str(row.get("criticality") or "high").strip().lower()
    names = row.get("asset_names") or []
    return (
        str(row.get("name") or "").strip(),
        str(row.get("business_service") or "").strip(),
        str(row.get("owner") or "").strip(),
        criticality,
        [str(n).strip() for n in names] if isinstance(names, list) else [],
    )


def _same_record(a: SourceRecord, b: SourceRecord) -> bool:
    """Whether *a* and *b* are the same record: one address, or both a hand row of one source with no id."""
    if a.source != b.source:
        return False
    return a.external_id == b.external_id


@dataclass
class WritePlan:
    """What :func:`write_rows` writes: the primary assets in their new order, and the ids to delete."""

    assets: list[StoredAsset] = field(default_factory=list)
    changed: set[int] = field(default_factory=set)  # indexes in ``assets`` whose row or records changed
    moved: set[int] = field(default_factory=set)  # indexes in ``assets`` whose place alone changed
    delete: list[uuid.UUID] = field(default_factory=list)

    @property
    def is_noop(self) -> bool:
        return not self.changed and not self.moved and not self.delete


def plan_write(stored: list[StoredAsset], rows: Iterable[Mapping[str, Any]]) -> WritePlan:
    """The plan of a save of *rows* over the *stored* primary assets (no I/O; see the module docstring)."""
    by_key = {asset.key: asset for asset in stored}
    by_address: dict[tuple[str, str], StoredAsset] = {}
    for asset in stored:
        for record in asset.records:
            if record.address:
                by_address.setdefault(record.address, asset)
    served = {id(asset): _compared(served_row(asset)) for asset in stored}
    plan = WritePlan()
    placed: set[int] = set()
    for row in rows:
        record = SourceRecord.from_row(row)
        key = name_key(record.name)
        if not key:
            continue
        found = by_address.get(record.address) if record.address else None
        if found is None:
            found = by_key.get(key)
        if found is not None and id(found) in placed:
            continue  # a second row of one primary asset: the first row is the one kept
        if found is None:
            asset = StoredAsset(id=None, name=record.name, records=[record])
            by_key[key] = asset
            changed = True
        elif served.get(id(found)) != _compared(row):
            asset = found
            kept = [r for r in asset.records if not _same_record(r, record)]
            at = next((i for i, r in enumerate(asset.records) if _same_record(r, record)), len(kept))
            kept.insert(min(at, len(kept)), record)
            asset.records = kept
            holder = by_key.get(key)
            if not is_platform_source(record.source) and (holder is None or holder is asset):
                by_key.pop(asset.key, None)
                asset.name = record.name
                by_key[key] = asset
            changed = True
        else:
            asset = found
            changed = False
        placed.add(id(asset))
        position = len(plan.assets) + 1
        moved = asset.position != position
        asset.position = position
        if changed:
            plan.changed.add(len(plan.assets))
        elif moved:
            plan.moved.add(len(plan.assets))
        plan.assets.append(asset)
    plan.delete = [asset.id for asset in stored if id(asset) not in placed and asset.id is not None]
    return plan


def _record_of(row: InventoryPrimaryAssetRecord, asset_name: str) -> SourceRecord:
    fields = dict(row.fields or {})
    return SourceRecord(
        source=str(row.source or "manual"),
        external_id=str(row.external_id or ""),
        name=str(fields.pop("name", "") or asset_name),
        fields={k: fields[k] for k in MERGED_FIELDS if k in fields},
        sync_id=str(row.sync_id or ""),
    )


async def load(db: AsyncSession, organization_id: uuid.UUID) -> list[StoredAsset]:
    """The primary assets of *organization_id* with their records, in their list order."""
    assets = (
        (
            await db.execute(
                select(InventoryPrimaryAsset)
                .where(InventoryPrimaryAsset.organization_id == organization_id)
                .order_by(InventoryPrimaryAsset.position, InventoryPrimaryAsset.name_key)
            )
        )
        .scalars()
        .all()
    )
    records = (
        (
            await db.execute(
                select(InventoryPrimaryAssetRecord)
                .where(InventoryPrimaryAssetRecord.organization_id == organization_id)
                .order_by(InventoryPrimaryAssetRecord.created_at, InventoryPrimaryAssetRecord.id)
            )
        )
        .scalars()
        .all()
    )
    out = [StoredAsset(id=a.id, name=a.name, position=a.position) for a in assets]
    by_id = {asset.id: asset for asset in out}
    for record in records:
        asset = by_id.get(record.primary_asset_id)
        if asset is not None:
            asset.records.append(_record_of(record, asset.name))
    return out


async def stored_rows(db: Any, organization_id: object) -> list[dict[str, Any]] | None:
    """The served rows of *organization_id* (see :func:`served_row`), or ``None`` when it has none.

    Never raises: a session that cannot answer answers ``None`` (the caller keeps the profile's
    value); the read runs in its own savepoint so a refused read never aborts the caller.
    """
    if not isinstance(organization_id, uuid.UUID) or not isinstance(db, AsyncSession):
        return None
    try:
        async with db.begin_nested():
            assets = await load(db, organization_id)
    except Exception:  # never a reason to fail a read: the profile's values stand
        logger.debug("primary assets unreadable for %s", organization_id, exc_info=True)
        return None
    return [served_row(asset) for asset in assets] or None


async def write_rows(db: AsyncSession, organization_id: uuid.UUID, rows: Iterable[Mapping[str, Any]]) -> bool:
    """Write the saved *rows* (see :func:`plan_write`); whether anything changed."""
    plan = plan_write(await load(db, organization_id), rows)
    if plan.is_noop:
        return False
    if plan.delete:
        await db.execute(
            delete(InventoryPrimaryAsset).where(
                InventoryPrimaryAsset.organization_id == organization_id, InventoryPrimaryAsset.id.in_(plan.delete)
            )
        )
    for index in sorted(plan.moved):
        asset = plan.assets[index]
        moved_row = await db.get(InventoryPrimaryAsset, asset.id) if asset.id is not None else None
        if moved_row is not None:
            moved_row.position = asset.position
    for index in sorted(plan.changed):
        asset = plan.assets[index]
        merged = MergedPrimaryAsset(name=asset.name, records=list(asset.records)).as_row()
        columns = {
            "name": asset.name,
            "name_key": asset.key,
            "business_service": merged["business_service"][:200],
            "owner": merged["owner"][:200],
            "criticality": merged["criticality"],
            "asset_names": merged["asset_names"],
            "sources": merged["sources"],
            "position": asset.position,
        }
        if asset.id is None:
            asset.id = uuid.uuid4()
            db.add(InventoryPrimaryAsset(id=asset.id, organization_id=organization_id, **columns))
        else:
            row = await db.get(InventoryPrimaryAsset, asset.id)
            if row is None:
                continue
            for name, value in columns.items():
                setattr(row, name, value)
            await db.execute(
                delete(InventoryPrimaryAssetRecord).where(InventoryPrimaryAssetRecord.primary_asset_id == asset.id)
            )
        await db.flush()
        for record in asset.records:
            db.add(
                InventoryPrimaryAssetRecord(
                    organization_id=organization_id,
                    primary_asset_id=asset.id,
                    source=record.source,
                    external_id=record.external_id,
                    sync_id=record.sync_id,
                    fields={"name": record.name, **dict(record.fields)},
                )
            )
    await db.flush()
    return True
