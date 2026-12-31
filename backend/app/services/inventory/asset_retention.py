# SPDX-License-Identifier: Apache-2.0

"""The records of the assets removed because no source had seen them, and their return (#7459).

A source goes on listing a computer long after it last saw it, and a platform XTM One pushed the asset to sends it
back. So a removal leaves one row per record (``organization_asset_removals``):

- :func:`mark_removed` writes it, with the newest last seen date of the whole asset and what people had set;
- :func:`returning` keeps a listed record out until it comes with a newer date; no date is not a newer one;
- :func:`give_back` and :func:`give_back_owners` put back what people had set once the record is written again;
- :func:`note_read` and :func:`tidy` drop the rows nothing needs any more.

A new id at the source is a new asset: it is judged on its own date. Which assets are removed is decided in
``services/ctem/assets/asset_removal.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, false, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import (
    OrganizationAssetGroup,
    OrganizationAssetGroupMember,
    OrganizationAssetRecord,
    OrganizationAssetRemoval,
    OrganizationPrimaryAssetLink,
)
from app.services.inventory import asset_identity as identity
from app.services.inventory import person_values

#: The origin of a removal in the change log: what a reader filters on to see what a run removed.
ORIGIN = "retention"
#: How long what people set on a removed asset is kept once its source no longer lists it.
KEEP_DAYS = 365
_CHUNK = 1000

Ref = tuple[str, str]


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def is_newer(last_seen: Any, removal: OrganizationAssetRemoval) -> bool:
    """Whether a row's *last_seen* says its asset was seen after its removal (pure); no date never does."""
    seen = identity._row_last_seen(last_seen)
    return seen is not None and _utc(seen) > _utc(removal.last_seen_at)


async def removals_of(
    db: AsyncSession, organization_id: uuid.UUID, refs: Collection[Ref]
) -> dict[Ref, OrganizationAssetRemoval]:
    """The removals of the records *refs* ``(source, external_id)`` name."""
    rem = OrganizationAssetRemoval
    wanted = sorted(set(refs))
    out: dict[Ref, OrganizationAssetRemoval] = {}
    for start in range(0, len(wanted), _CHUNK):
        rows = await db.execute(
            select(rem).where(
                rem.organization_id == organization_id,
                tuple_(rem.source, rem.external_id).in_(wanted[start : start + _CHUNK]),
            )
        )
        out |= {(r.source, r.external_id): r for r in rows.scalars()}
    return out


async def source_removals(
    db: AsyncSession, organization_id: uuid.UUID, source: str
) -> dict[str, OrganizationAssetRemoval]:
    """Every removal of *source*, by external id."""
    rem = OrganizationAssetRemoval
    rows = await db.execute(select(rem).where(rem.organization_id == organization_id, rem.source == source))
    return {r.external_id: r for r in rows.scalars()}


def _person_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """The values of *row* its next sync would have kept: the local fields and what a person typed (pure)."""
    from app.services.inventory.platform_import import SOURCED_FIELDS
    from app.services.organization.profile import SET_BY_PERSON

    return {name: row[name] for name in (*SOURCED_FIELDS["assets"][3], SET_BY_PERSON) if row.get(name)}


async def mark_removed(
    db: AsyncSession,
    organization_id: uuid.UUID,
    records: Sequence[OrganizationAssetRecord],
    *,
    pushed: Mapping[str, Iterable[Ref]],
    at: datetime,
) -> None:
    """Leave the removal of *records*, every record of the assets about to go, before they are deleted.

    *pushed*: per asset id, the records other platforms hold because XTM One sent them the asset. One not read back
    yet has no record here, and would otherwise bring the asset back at the next read of that platform.
    """
    ids = [r.id for r in records]
    asset_ids = {r.asset_id for r in records if r.asset_id is not None}
    member, link = OrganizationAssetGroupMember, OrganizationPrimaryAssetLink
    groups: dict[uuid.UUID, list[str]] = {}
    links: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for start in range(0, len(ids), _CHUNK):
        part = ids[start : start + _CHUNK]
        for record_id, group_id in (
            await db.execute(
                select(member.record_id, member.group_id).where(
                    member.record_id.in_(part), member.source == "manual"
                )
            )
        ).all():
            groups.setdefault(record_id, []).append(str(group_id))
        # A person's links, and the synced ones a person removed: the sync would add those again.
        for held in (
            await db.execute(
                select(link).where(link.record_id.in_(part), or_(link.source == "manual", link.removed.is_(True)))
            )
        ).scalars():
            links.setdefault(held.record_id or uuid.UUID(int=0), []).append(
                {
                    "primary_asset_key": held.primary_asset_key,
                    "source": held.source,
                    "external_id": held.external_id,
                    "roles": list(held.roles or []),
                    "inherited_needs": dict(held.inherited_needs or {}),
                    "via": held.via,
                    "removed": bool(held.removed),
                }
            )
    keys: dict[uuid.UUID, str] = {
        asset_id: str(key)
        for asset_id, key in (
            await db.execute(
                select(OrganizationAsset.id, OrganizationAsset.canonical_key).where(OrganizationAsset.id.in_(asset_ids))
            )
        ).all()
    }
    owned = await _owned_keys(db, organization_id, set(keys.values()))
    newest: dict[uuid.UUID, datetime] = {}
    names: dict[uuid.UUID, str] = {}
    for record in records:
        if record.asset_id is None:
            continue
        names.setdefault(record.asset_id, record.name)
        if record.last_seen_at is not None:
            seen = _utc(record.last_seen_at)
            newest[record.asset_id] = max(seen, newest.get(record.asset_id, seen))
    rows: dict[Ref, OrganizationAssetRemoval] = {}
    for record in records:
        if record.asset_id is None or record.asset_id not in newest:
            continue
        key = keys.get(record.asset_id, "")
        kept = {
            "row": _person_row(record.fields or {}),
            "groups": groups.get(record.id, []),
            "links": links.get(record.id, []),
            "asset_key": key if key in owned else "",
        }
        rows[record.source, record.external_id] = OrganizationAssetRemoval(
            organization_id=organization_id,
            source=record.source,
            external_id=record.external_id,
            sync_id=record.sync_id,
            name=record.name,
            last_seen_at=newest[record.asset_id],
            removed_at=at,
            kept={k: v for k, v in kept.items() if v},
        )
    for asset_id, seen in newest.items():
        for source, external_id in pushed.get(str(asset_id), ()):
            rows.setdefault(
                (source, external_id),
                OrganizationAssetRemoval(
                    organization_id=organization_id,
                    source=source,
                    external_id=external_id,
                    name=names[asset_id],
                    last_seen_at=seen,
                    removed_at=at,
                    kept={},
                ),
            )
    await _forget(db, organization_id, list(rows))
    db.add_all(rows.values())
    await db.flush()


async def _owned_keys(db: AsyncSession, organization_id: uuid.UUID, keys: set[str]) -> set[str]:
    """The assets of *keys* (canonical keys) whose owner a person set: that row outlives its asset."""
    from app.models.organization_asset_owner import OrganizationAssetOwner as Owner
    from app.services.inventory.asset_owners import BY_PERSON

    if not keys:
        return set()
    rows = await db.execute(
        select(Owner.subject_key).where(
            Owner.organization_id == organization_id,
            Owner.subject_kind == "asset",
            Owner.origin == BY_PERSON,
            Owner.subject_key.in_(keys),
        )
    )
    return {str(k) for k in rows.scalars()}


async def _forget(db: AsyncSession, organization_id: uuid.UUID, refs: Sequence[Ref]) -> None:
    rem = OrganizationAssetRemoval
    for start in range(0, len(refs), _CHUNK):
        await db.execute(
            delete(rem).where(
                rem.organization_id == organization_id,
                tuple_(rem.source, rem.external_id).in_(list(refs[start : start + _CHUNK])),
            )
        )


async def returning(
    db: AsyncSession,
    organization_id: uuid.UUID,
    rows: Sequence[dict[str, Any]],
    *,
    restoring: bool = False,
) -> tuple[list[dict[str, Any]], dict[Ref, dict[str, Any]], int]:
    """The *rows* no record holds that may be written, what to give back per ref, and how many stay out.

    A removed row seen again since carries what people had set, as its sync would have kept it. *restoring*: a
    person puts the record back from the change log, whatever its date.
    """
    held = await removals_of(db, organization_id, [(r["source"], r["external_id"]) for r in rows])
    if not held:
        return list(rows), {}, 0
    from app.services.inventory.asset_records import person_precedence

    precedence = await person_precedence(db, organization_id, ((h.kept or {}).get("row") or {} for h in held.values()))
    out: list[dict[str, Any]] = []
    back: dict[Ref, dict[str, Any]] = {}
    for row in rows:
        ref = (row["source"], row["external_id"])
        removal = held.get(ref)
        if removal is None:
            out.append(row)
            continue
        if removal.blocks and not restoring and not is_newer(row.get("last_seen"), removal):
            continue
        back[ref] = dict(removal.kept or {})
        person = dict(back[ref].get("row") or {})
        if person and not restoring:
            local = {k: v for k, v in person.items() if k in _local_fields() and not row.get(k)}
            row = person_values.keep(person, {**row, **local}, precedence)
        out.append(row)
    await _forget(db, organization_id, list(back))
    return out, back, len(rows) - len(out)


def _local_fields() -> tuple[str, ...]:
    from app.services.inventory.platform_import import SOURCED_FIELDS

    return SOURCED_FIELDS["assets"][3]


async def give_back(
    db: AsyncSession,
    organization_id: uuid.UUID,
    records: Iterable[OrganizationAssetRecord],
    back: Mapping[Ref, Mapping[str, Any]],
) -> None:
    """Put the *records* that returned in the groups and on the primary assets people had put them."""
    wanted = [(r, back[r.source, r.external_id]) for r in records if back.get((r.source, r.external_id))]
    group_ids = {uuid.UUID(g) for _r, kept in wanted for g in kept.get("groups") or []}
    grp, member = OrganizationAssetGroup, OrganizationAssetGroupMember
    alive: set[uuid.UUID] = set()
    taken: set[tuple[uuid.UUID, uuid.UUID]] = set()
    if group_ids:
        found = await db.execute(select(grp.id).where(grp.organization_id == organization_id, grp.id.in_(group_ids)))
        alive = set(found.scalars())
        rows = await db.execute(
            select(member.group_id, member.record_id).where(
                member.group_id.in_(group_ids), member.record_id.in_([r.id for r, _k in wanted])
            )
        )
        taken = {(g, r) for g, r in rows.all()}
    for record, kept in wanted:
        for raw in kept.get("groups") or []:
            group_id = uuid.UUID(raw)
            if group_id in alive and (group_id, record.id) not in taken:
                db.add(member(group_id=group_id, record_id=record.id, source="manual"))
        for link in kept.get("links") or []:
            db.add(OrganizationPrimaryAssetLink(organization_id=organization_id, record_id=record.id, **link))
    if wanted:
        await db.flush()


async def give_back_owners(
    db: AsyncSession,
    organization_id: uuid.UUID,
    records: Iterable[OrganizationAssetRecord],
    back: Mapping[Ref, Mapping[str, Any]],
) -> None:
    """The owner a person set on a removed asset follows the *records* that returned, once they are matched."""
    old = {r.id: str(back.get((r.source, r.external_id), {}).get("asset_key") or "") for r in records}
    old = {record_id: key for record_id, key in old.items() if key}
    if not old:
        return
    from app.services.inventory import asset_owners

    rec = OrganizationAssetRecord
    rows = await db.execute(
        select(rec.id, OrganizationAsset.canonical_key)
        .join(OrganizationAsset, OrganizationAsset.id == rec.asset_id)
        .where(rec.id.in_(list(old)))
    )
    moved = {old[record_id]: str(key) for record_id, key in rows.all()}
    await asset_owners.follow_assets(db, organization_id, moved)


async def note_read(
    db: AsyncSession,
    organization_id: uuid.UUID,
    source: str,
    *,
    listed: Sequence[str],
    unlisted: Sequence[str],
    now: datetime | None = None,
) -> None:
    """What a complete read of *source* says of its removed records: *listed* by it, or no longer (*unlisted*).

    A record its source no longer lists cannot come back by itself, so its row goes, unless people had set something
    on it: that is kept :data:`KEEP_DAYS` days, for the day the asset is seen again.
    """
    rem = OrganizationAssetRemoval
    mine = (rem.organization_id == organization_id, rem.source == source)
    for start in range(0, len(listed), _CHUNK):
        await db.execute(
            update(rem)
            .where(*mine, rem.gone_at.is_not(None), rem.external_id.in_(list(listed[start : start + _CHUNK])))
            .values(gone_at=None)
        )
    for start in range(0, len(unlisted), _CHUNK):
        part = rem.external_id.in_(list(unlisted[start : start + _CHUNK]))
        await db.execute(delete(rem).where(*mine, part, rem.kept == {}))
        await db.execute(
            update(rem).where(*mine, part, rem.gone_at.is_(None)).values(gone_at=now or datetime.now(UTC))
        )


async def tidy(
    db: AsyncSession, organization_id: uuid.UUID, *, cutoff: datetime | None, sources: Collection[str], now: datetime
) -> None:
    """Follow the settings and drop the rows nothing needs (once per run, #7459).

    *cutoff*: the date before which an unseen asset is removed today (``None``: removal is off). An asset removed
    under a stricter setting may come back with the date it has. *sources*: those a sync still reads.
    """
    rem = OrganizationAssetRemoval
    mine = rem.organization_id == organization_id
    removed_today = false() if cutoff is None else rem.last_seen_at < cutoff
    await db.execute(update(rem).where(mine, rem.blocks != removed_today).values(blocks=removed_today))
    unread = rem.source.not_in(sorted(sources))
    await db.execute(update(rem).where(mine, unread, rem.gone_at.is_(None)).values(gone_at=now))
    await db.execute(
        delete(rem).where(
            mine,
            or_(
                (rem.kept == {}) & or_(rem.blocks.is_(False), rem.gone_at.is_not(None)),
                rem.gone_at < now - timedelta(days=KEEP_DAYS),
            ),
        )
    )
