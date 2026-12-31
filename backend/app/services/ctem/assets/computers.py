# SPDX-License-Identifier: Apache-2.0

"""Which inventory records are one computer, by the inventory's own identifiers (#7440).

The records of one asset are one computer. So are those of two assets that share a serial number, a device id or a
MAC address and that the inventory keeps apart only because one source lists both: no more reliable key tells them
apart (:func:`~app.services.inventory.asset_identity.told_apart`) and no administrator split them. A MAC address counts
only between assets whose records go by one same host name and whose device ids are known (#7442), and a value many
assets hold names none of them: a dock or an adapter lends its address to every computer it serves. A name alone
never makes two assets one.

A record's own id (``OWN_RECORD_ID``, #7442) names one record, so the asset of that record and those of its copies are one
computer too, however many copies a source kept (#7449). A copy whose serial number, cloud resource id or device id
differs from the record's is a copy put on another computer: it joins nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.core import clock

#: Values read per query.
_CHUNK = 500


@dataclass(frozen=True)
class Computer:
    """One computer, as the inventory knows it from one of its records."""

    record_id: uuid.UUID
    #: Its assets; none for a record the inventory has not matched yet.
    assets: frozenset[uuid.UUID]
    #: Its records, each with when its source last saw it.
    records: Mapping[uuid.UUID, datetime | None]
    #: The host names the records of its own asset go by.
    names: frozenset[str] = frozenset()
    #: The serial numbers and cloud resource ids of its own asset.
    hardware: Mapping[str, frozenset[str]] = field(default_factory=dict)
    #: The assets an administrator split from its own, among those read with it.
    split_from: frozenset[uuid.UUID] = frozenset()

    @property
    def lock_keys(self) -> tuple[str, ...]:
        """What two openings about this computer both lock, whichever record each starts from."""
        if not self.assets:
            return (f"computer:record/{self.record_id}",)
        return tuple(f"computer:asset/{asset_id}" for asset_id in sorted(self.assets))

    @property
    def seen(self) -> datetime | None:
        """When the source of its own record last saw it."""
        return self.records.get(self.record_id)

    def silent_again(self, since: datetime, limit: datetime) -> bool:
        """Whether it was active after *since* and went silent: its own record, or another one not seen since *limit*."""
        own = self.seen
        if own is not None and own > since:
            return True
        return any(at is not None and since < at < limit for at in self.records.values())

    def told_apart_from(self, other: Computer) -> bool:
        """Whether the inventory says *other* is another computer: its hardware differs, or a person split them."""
        if self.split_from & other.assets or other.split_from & self.assets:
            return True
        return any(
            held and theirs and not (held & theirs)
            for kind, held in self.hardware.items()
            if (theirs := other.hardware.get(kind)) is not None
        )


@dataclass
class _Asset:
    """What is read of one asset."""

    records: dict[uuid.UUID, datetime | None] = field(default_factory=dict)
    refs: list[Any] = field(default_factory=list)
    names: set[str] = field(default_factory=set)
    keys: dict[str, set[str]] = field(default_factory=dict)


async def computers_of(
    db: AsyncSession, organization_id: uuid.UUID, record_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, Computer]:
    """The computer of each of *record_ids*; a record the inventory no longer holds is absent."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory import asset_identity as identity

    wanted = sorted(set(record_ids))
    own: dict[uuid.UUID, tuple[uuid.UUID | None, datetime | None]] = {}
    for start in range(0, len(wanted), _CHUNK):
        rows = await db.execute(
            select(Rec.id, Rec.asset_id, Rec.last_seen_at).where(
                Rec.organization_id == organization_id, Rec.id.in_(wanted[start : start + _CHUNK])
            )
        )
        own.update({record_id: (asset_id, clock.as_utc(seen)) for record_id, asset_id, seen in rows.all()})
    mine = {asset_id for asset_id, _seen in own.values() if asset_id is not None}
    if not mine:
        return {rid: Computer(rid, frozenset(), {rid: seen}) for rid, (_asset, seen) in own.items()}
    order = await _key_order(db, organization_id)
    kinds = [k for k in identity.MACHINE_KINDS if k in order]
    if "device_id" in order:
        kinds.append(identity.OWN_RECORD_ID)  # compared where a device id is, as the inventory does
    sharing = await _sharing(db, organization_id, mine, kinds)
    assets, apart, same = await _joined(db, organization_id, mine, sharing, order)
    out: dict[uuid.UUID, Computer] = {}
    for record_id, (asset_id, seen) in own.items():
        if asset_id is None or asset_id not in assets:
            out[record_id] = Computer(record_id, frozenset(), {record_id: seen})
            continue
        records = {rid: at for other in same[asset_id] for rid, at in assets[other].records.items()}
        out[record_id] = Computer(
            record_id,
            frozenset(same[asset_id]),
            {**records, record_id: seen},
            frozenset(assets[asset_id].names),
            {kind: frozenset(assets[asset_id].keys.get(kind, ())) for kind in identity.CHAIN_VETO_KINDS},
            frozenset(apart.get(asset_id, ())),
        )
    return out


async def assets_by_own_id(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, frozenset[uuid.UUID]]:
    """Per asset of *asset_ids* holding a record's own id (#7442), the assets of its computer by that id (#7449).

    Its own asset at least. An asset holding none is absent, and nothing more is read when they all are.
    """
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.asset_identity import OWN_RECORD_ID

    ordered = sorted(set(asset_ids))
    mine: set[uuid.UUID] = set()
    for start in range(0, len(ordered), _CHUNK):
        rows = await db.execute(
            select(Rec.asset_id)
            .join(Ident, Ident.record_id == Rec.id)
            .where(
                Rec.organization_id == organization_id,
                Rec.asset_id.in_(ordered[start : start + _CHUNK]),
                Ident.kind == OWN_RECORD_ID,
            )
            .distinct()
        )
        mine |= {asset_id for asset_id in rows.scalars() if asset_id is not None}
    alone = {asset_id: frozenset({asset_id}) for asset_id in mine}
    sharing = await _sharing(db, organization_id, mine, [OWN_RECORD_ID]) if mine else {}
    if not sharing:
        return alone
    order = await _key_order(db, organization_id)
    if "device_id" not in order:
        return alone
    _assets, _apart, same = await _joined(db, organization_id, mine, sharing, order)
    return {asset_id: frozenset(held) for asset_id, held in same.items()}


async def _joined(
    db: AsyncSession,
    organization_id: uuid.UUID,
    mine: set[uuid.UUID],
    sharing: Mapping[tuple[str, str], set[uuid.UUID]],
    order: Sequence[str],
) -> tuple[dict[uuid.UUID, _Asset], dict[uuid.UUID, set[uuid.UUID]], dict[uuid.UUID, set[uuid.UUID]]]:
    """The assets read, those a person split from each, and per asset of *mine* those *sharing* makes one with it."""
    from app.services.inventory import asset_identity as identity
    from app.services.inventory import asset_store

    assets = await _read_assets(db, organization_id, mine | {a for held in sharing.values() for a in held})
    decisions = await asset_store.load_decisions(db, organization_id)
    apart = identity.split_pairs({asset_id: asset.refs for asset_id, asset in assets.items()}, decisions)
    same: dict[uuid.UUID, set[uuid.UUID]] = {asset_id: {asset_id} for asset_id in mine}
    for (kind, value), listed in sharing.items():
        held = listed & assets.keys()
        if kind == identity.OWN_RECORD_ID:
            held = _copies(value, held, assets, apart)
        for left in held & mine:
            for right in held - {left} - apart.get(left, set()):
                a, b = assets[left], assets[right]
                if kind == identity.OWN_RECORD_ID:
                    if not _differ(a, b):
                        same[left].add(right)
                    continue
                if kind == "mac" and not a.names & b.names:
                    continue
                if kind == "mac" and identity.device_id_unknown(a.keys, b.keys):
                    continue  # #7442: the inventory asked for more than this address and kept them apart
                if not identity.told_apart(a.keys, b.keys, kind, order):
                    same[left].add(right)
    return assets, apart, same


def _differ(a: _Asset, b: _Asset) -> bool:
    """Whether two assets hold different serial numbers, cloud resource ids or device ids (pure).

    Whatever the key order: a record's own id proves less than any of them.
    """
    from app.services.inventory.asset_identity import CHAIN_VETO_KINDS

    pairs = ((a.keys.get(kind), b.keys.get(kind)) for kind in (*CHAIN_VETO_KINDS, "device_id"))
    return any(held and theirs and not (held & theirs) for held, theirs in pairs)


def _copies(
    value: str,
    held: set[uuid.UUID],
    assets: Mapping[uuid.UUID, _Asset],
    apart: Mapping[uuid.UUID, set[uuid.UUID]],
) -> set[uuid.UUID]:
    """Of the assets *held* that carry the own id *value*, those not told apart from the record it names (pure).

    Without this a copy put on another computer would make that computer one with the other copies.
    """
    from app.services.inventory.asset_identity import normalize_identifier

    named = {
        a for a in held if any(normalize_identifier("device_id", ref.external_id) == value for ref in assets[a].refs)
    }
    return {
        a for a in held if a in named or not any(n in apart.get(a, ()) or _differ(assets[a], assets[n]) for n in named)
    }


async def _key_order(db: AsyncSession, organization_id: uuid.UUID) -> tuple[str, ...]:
    """The strong keys of the organization, the most reliable first, as its inventory matches on them."""
    from app.services.domain_settings import stored_profile
    from app.services.inventory import asset_store
    from app.services.inventory.asset_identity import DEFAULT_KEY_ORDER
    from app.services.organization.profile import current_version

    version = await current_version(db, organization_id)
    order, _precedence = asset_store.identity_settings(await stored_profile(db, version))
    return tuple(order or DEFAULT_KEY_ORDER)


async def _sharing(
    db: AsyncSession, organization_id: uuid.UUID, assets: set[uuid.UUID], kinds: Sequence[str]
) -> dict[tuple[str, str], set[uuid.UUID]]:
    """Per ``(kind, value)`` one of *assets* holds, every asset holding it, for the values a few assets share.

    A record's own id names one record however many copies of it there are (#7449): no bound.
    """
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.asset_identity import MAX_VALUE_MATCHES, NO_DEVICE_IDS, OWN_RECORD_ID

    ordered, values = sorted(assets), set()
    for start in range(0, len(ordered), _CHUNK):
        rows = await db.execute(
            select(Ident.kind, Ident.value)
            .join(Rec, Rec.id == Ident.record_id)
            .where(
                Rec.organization_id == organization_id,
                Rec.asset_id.in_(ordered[start : start + _CHUNK]),
                Ident.kind.in_(kinds),
                Ident.value.not_in(NO_DEVICE_IDS),
            )
            .distinct()
        )
        values |= {(kind, value) for kind, value in rows.all()}
    listed = sorted(values)
    out: dict[tuple[str, str], set[uuid.UUID]] = {}
    holders = func.count(Rec.asset_id.distinct())
    for start in range(0, len(listed), _CHUNK):
        found = await db.execute(
            select(Ident.kind, Ident.value, func.array_agg(Rec.asset_id.distinct()))
            .join(Rec, Rec.id == Ident.record_id)
            .where(
                Ident.organization_id == organization_id,
                tuple_(Ident.kind, Ident.value).in_(listed[start : start + _CHUNK]),
                Rec.asset_id.is_not(None),
            )
            .group_by(Ident.kind, Ident.value)
            .having(holders > 1, or_(Ident.kind == OWN_RECORD_ID, holders <= MAX_VALUE_MATCHES))
        )
        out.update({(kind, value): {a for a in held if a is not None} for kind, value, held in found.all()})
    return out


async def _read_assets(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: set[uuid.UUID]
) -> dict[uuid.UUID, _Asset]:
    """The records of *asset_ids*, their host names and their strong keys."""
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory import asset_identity as identity

    out: dict[uuid.UUID, _Asset] = {}
    ordered = sorted(asset_ids)
    for start in range(0, len(ordered), _CHUNK):
        held = (Rec.organization_id == organization_id, Rec.asset_id.in_(ordered[start : start + _CHUNK]))
        rows = await db.execute(
            select(
                Rec.asset_id, Rec.id, Rec.source, Rec.external_id, Rec.name, Rec.fields["hostname"], Rec.last_seen_at
            ).where(*held)
        )
        for asset_id, record_id, source, external_id, name, hostname, seen in rows.all():
            if asset_id is None:
                continue
            asset = out.setdefault(asset_id, _Asset())
            asset.records[record_id] = clock.as_utc(seen)
            asset.refs.append(identity.RecordRef(source, external_id))
            asset.names |= identity.host_names(name, hostname)
        keys = await db.execute(
            select(Rec.asset_id, Ident.kind, Ident.value)
            .join(Ident, Ident.record_id == Rec.id)
            .where(*held, Ident.kind.in_((*identity.DEFAULT_KEY_ORDER, identity.OWN_RECORD_ID)))
        )
        for asset_id, kind, value in keys.all():
            if asset_id is None:
                continue
            out[asset_id].keys.setdefault(kind, set()).add(value)
    return out


__all__ = ["Computer", "assets_by_own_id", "computers_of"]
