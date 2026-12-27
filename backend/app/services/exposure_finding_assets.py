# SPDX-License-Identifier: Apache-2.0

"""Exposure findings on inventory assets (#5204): the link, its upkeep and the per-asset read.

A finding (``exposure_findings``) names its asset as its reader keys it
(``asset_key``) and by the names and identity keys the source gave
(``identity_keys``). This module resolves that to the canonical inventory asset
(``organization_assets.id``) with the inventory identity index the asset lookup
already reads (:func:`organization_asset_store.identifier_index`, the tiers of
``lookup_assets``), never a matcher of its own:

1. the source reference ``(provider, asset_key)`` of one of the asset's records;
2. else the asset key, then each identity key, read through
   :meth:`IdentifierIndex.match`; the first value naming exactly one asset wins,
   a value two assets hold (a shared IP) is skipped.

One resolution per ``(organization, provider, asset key)``: every finding of one
asset of one read lands on the same inventory asset, written by one ``UPDATE``.

When the link is written:

- at record time, for the assets a read wrote (:func:`link_read`, called by
  ``exposure_findings.record``), in a savepoint: a failure leaves the rows
  unlinked and the hourly pass resolves them;
- by the hourly findings pass (:func:`link_pending`, before the retention):
  findings never tried (deliveries, the rows of before #5204: the backfill), the
  ones whose asset left the inventory, and the unlinked ones tried before the
  inventory last changed (a re-keyed or merged asset).

``asset_id`` carries no foreign key: the canonical store is rewritten by
delete-and-insert keeping its asset ids, and ``ON DELETE SET NULL`` would drop
every link at each rebuild. A read joins the existing assets, so an id whose
asset is gone is read as unlinked.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Asset keys one hourly pass resolves per organization; the rest waits for the next pass (kept by retention).
LINK_BATCH = 5000
#: Asset keys one ``UPDATE`` names.
UPDATE_CHUNK = 500
#: The sortable columns of an asset's findings (the table's column keys).
SORT_KEYS: tuple[str, ...] = (
    "finding",
    "software",
    "kind",
    "severity",
    "state",
    "source",
    "first_seen",
    "last_seen",
)
#: Most rows one page answers.
MAX_PAGE = 500


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class AssetIndex:
    """The organization's inventory as the linker reads it: the identifier index and the record references."""

    index: Any
    #: ``(source lower-case, external id)`` -> the asset ids of the records with that reference.
    refs: Mapping[tuple[str, str], frozenset[uuid.UUID]]

    def resolve(self, provider: str, asset_key: str, identity_keys: Iterable[str]) -> uuid.UUID | None:
        """The one inventory asset a finding of *provider* keyed *asset_key* sits on, else ``None`` (pure)."""
        held = self.refs.get((str(provider or "").strip().lower(), str(asset_key or "").strip()))
        if held and len(held) == 1:
            return next(iter(held))
        for value in dict.fromkeys([asset_key, *identity_keys]):
            text_value = str(value or "").strip()
            if not text_value:
                continue
            _kind, found = self.index.match(text_value)
            if len(found) == 1:
                asset_id: uuid.UUID = found[0].id
                return asset_id
        return None


async def asset_index(db: AsyncSession, organization_id: uuid.UUID) -> AssetIndex:
    """The inventory of *organization_id* for :meth:`AssetIndex.resolve`, read once."""
    from app.services.inventory import asset_store as store

    index = await store.identifier_index(db, organization_id)
    refs: dict[tuple[str, str], set[uuid.UUID]] = {}
    for asset in index.assets.values():
        for source, external_id in asset.refs:
            refs.setdefault((source.strip().lower(), external_id.strip()), set()).add(asset.id)
    return AssetIndex(index=index, refs={k: frozenset(v) for k, v in refs.items()})


async def _write_links(
    db: AsyncSession,
    organization_id: uuid.UUID,
    provider: str,
    links: Mapping[str, uuid.UUID | None],
    *,
    integration_id: str | None = None,
    now: datetime,
) -> int:
    """Write the resolved asset of each asset key of *provider*; answer the rows changed."""
    from app.models.exposure_finding import ExposureFinding as F

    by_target: dict[uuid.UUID | None, list[str]] = {}
    for key, target in links.items():
        by_target.setdefault(target, []).append(key)
    changed = 0
    for target, keys in by_target.items():
        for start in range(0, len(keys), UPDATE_CHUNK):
            where = [
                F.organization_id == organization_id,
                F.source_provider == provider,
                F.asset_key.in_(keys[start : start + UPDATE_CHUNK]),
            ]
            if integration_id is not None:
                where.append(F.integration_id == integration_id)
            done = await db.execute(
                update(F)
                .where(*where)
                .values(asset_id=target, asset_linked_at=now)
                .execution_options(synchronize_session=False)
            )
            changed += int(getattr(done, "rowcount", 0) or 0)
    return changed


async def link_read(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    integration_id: str,
    rows: Mapping[str, Sequence[Any]],
    assets: Iterable[str],
    now: datetime | None = None,
) -> int:
    """Link the findings a read wrote for *assets* (``FindingRow`` lists by asset key); never raises.

    Runs in a savepoint: a failure is logged and leaves the rows unlinked for the hourly pass.
    """
    wanted = [a for a in dict.fromkeys(assets) if a]
    if not wanted:
        return 0
    try:
        async with db.begin_nested():
            inventory = await asset_index(db, organization_id)
            links: dict[str, uuid.UUID | None] = {}
            for asset in wanted:
                keys = list(dict.fromkeys(k for row in rows.get(asset, ()) for k in getattr(row, "identity_keys", ())))
                links[asset] = inventory.resolve(provider, asset, keys)
            return await _write_links(
                db, organization_id, provider, links, integration_id=integration_id, now=now or _now()
            )
    except Exception:
        logger.warning("exposure findings of a %s read: asset links not written", provider, exc_info=True)
        return 0


def pending_clause(organization_id: uuid.UUID, inventory_changed_at: datetime | None) -> Any:
    """The findings of *organization_id* whose link is owed: never tried, asset gone, or tried before the last change."""
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.organization_asset import OrganizationAsset as A

    asset_there = exists().where(A.id == F.asset_id, A.organization_id == organization_id)
    owed = [
        F.asset_linked_at.is_(None),
        and_(F.asset_id.is_not(None), ~asset_there),
    ]
    if inventory_changed_at is not None:
        owed.append(and_(F.asset_id.is_(None), F.asset_linked_at < inventory_changed_at))
    return and_(F.organization_id == organization_id, or_(*owed))


async def link_pending(db: AsyncSession, *, now: datetime | None = None, batch: int = LINK_BATCH) -> int:
    """The hourly pass: resolve the owed links of every organization, *batch* asset keys each; answer rows changed.

    The caller commits. One organization failing is logged and skipped, never the pass.
    """
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.organization_asset import OrganizationAsset as A

    at = now or _now()
    changed = 0
    orgs = (await db.execute(select(F.organization_id).distinct())).scalars().all()
    for organization_id in orgs:
        try:
            async with db.begin_nested():
                changed_at = (
                    await db.execute(select(func.max(A.updated_at)).where(A.organization_id == organization_id))
                ).scalar()
                # The longest-owed first (never tried, then the oldest try), so a batch cap never starves a key.
                groups = (
                    await db.execute(
                        select(F.source_provider, F.asset_key)
                        .where(pending_clause(organization_id, changed_at))
                        .group_by(F.source_provider, F.asset_key)
                        .order_by(func.min(F.asset_linked_at).asc().nulls_first(), F.source_provider, F.asset_key)
                        .limit(batch)
                    )
                ).all()
                if not groups:
                    continue
                inventory = await asset_index(db, organization_id)
                wanted: dict[str, list[str]] = {}
                for provider, asset_key in groups:
                    wanted.setdefault(provider, []).append(asset_key)
                by_provider: dict[str, dict[str, uuid.UUID | None]] = {}
                for provider, keys in wanted.items():
                    # The identity keys of one finding per asset key: a source gives the same for every finding
                    # of one asset, and an asset of a large read holds thousands of rows.
                    identity: dict[str, list[str]] = {}
                    for start in range(0, len(keys), UPDATE_CHUNK):
                        for asset_key, identity_keys in (
                            await db.execute(
                                select(F.asset_key, F.identity_keys)
                                .where(
                                    F.organization_id == organization_id,
                                    F.source_provider == provider,
                                    F.asset_key.in_(keys[start : start + UPDATE_CHUNK]),
                                )
                                .distinct(F.asset_key)
                                .order_by(F.asset_key, F.last_seen_at.desc())
                            )
                        ).all():
                            identity[asset_key] = [str(k) for k in identity_keys or []]
                    by_provider[provider] = {
                        key: inventory.resolve(provider, key, identity.get(key, [])) for key in keys
                    }
                for provider, links in by_provider.items():
                    changed += await _write_links(db, organization_id, provider, links, now=at)
        except Exception:
            logger.warning("exposure findings of %s: asset links not resolved", organization_id, exc_info=True)
    return changed


async def follow_assets(
    db: AsyncSession, organization_id: uuid.UUID, *, moved: Mapping[uuid.UUID, uuid.UUID], parted: Iterable[uuid.UUID]
) -> None:
    """The findings of an asset that joined another one or came apart (#6627); the caller commits.

    *moved*: the asset that is gone -> the one its records are in now. *parted*: the assets whose records are now in
    several; their findings are owed a link, which the hourly pass writes from the source reference.
    """
    from app.models.exposure_finding import ExposureFinding as F

    apart = sorted(set(parted))
    for start in range(0, len(apart), UPDATE_CHUNK):
        await db.execute(
            update(F)
            .where(F.organization_id == organization_id, F.asset_id.in_(apart[start : start + UPDATE_CHUNK]))
            .values(asset_linked_at=None)
            .execution_options(synchronize_session=False)
        )
    joined: dict[uuid.UUID, list[uuid.UUID]] = {}
    for old, new in moved.items():
        if old not in apart:
            joined.setdefault(new, []).append(old)
    for new, old_ids in joined.items():
        await db.execute(
            update(F)
            .where(F.organization_id == organization_id, F.asset_id.in_(old_ids))
            .values(asset_id=new)
            .execution_options(synchronize_session=False)
        )


# ── read: the findings of one asset or of an asset group ─────────────────────


def _sort_column(key: str) -> Any:
    from app.models.exposure_finding import ExposureFinding as F

    if key == "severity":
        # #5231: the stored severity is on one scale (``exposure_findings.SEVERITIES``), most severe first.
        from app.services.exposure_findings import SEVERITIES

        return case({name: rank for rank, name in enumerate(SEVERITIES)}, value=F.severity, else_=9)
    if key == "state":
        from app.services.exposure_findings import state_sort_column

        return state_sort_column()
    if key == "finding":
        # #5245: the value the column shows, never the hidden key (``id:``, ``check:`` sorted before the rest).
        from app.services.exposure_findings import finding_sort_column

        return finding_sort_column()
    if key == "software":
        # #5293: the Software column, by the product its source names.
        from app.services.exposure_findings import software_sort_column

        return software_sort_column()
    return {
        "kind": F.kind,
        "source": F.source_provider,
        "first_seen": F.first_seen_at,
        "last_seen": F.last_seen_at,
    }[key]


async def list_for_assets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    assets: Any,
    *,
    states: Sequence[str] = (),
    kinds: Sequence[str] = (),
    severities: Sequence[str] = (),
    q: str = "",
    sort: str = "",
    order: str = "asc",
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """One page of the findings on *assets* (an asset id, or a subquery of asset ids), with the total and state counts.

    Default order: open first, then the newest sighting. *sort* is one of :data:`SORT_KEYS`, ``id`` breaks ties.
    The counts by state ignore *states*, so the filter's choices keep their figures. *kinds* and *severities*
    narrow the page, the total and the counts alike (every CTEM findings table filters on them, #5284).
    """
    from app.models.exposure_finding import FINDING_STATES
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.organization_asset import OrganizationAsset as A
    from app.services import exposure_findings as ef
    from app.services.inventory.asset_store import replaced_clause

    on_asset = F.asset_id == assets if isinstance(assets, uuid.UUID) else F.asset_id.in_(assets)
    base = [
        F.organization_id == organization_id,
        on_asset,
        exists().where(A.id == F.asset_id, A.organization_id == organization_id),
        # #6627: what its EDR found on a record the computer no longer reports under is out of date.
        ~replaced_clause(F.asset_id, F.source_provider, F.asset_key),
    ]
    if q.strip():
        like = f"%{q.strip().lower()[:100]}%"
        base.append(
            or_(
                func.lower(F.finding_key).like(like),
                func.lower(func.coalesce(F.title, "")).like(like),
                func.lower(func.coalesce(F.main_value, "")).like(like),
                func.lower(func.coalesce(F.software_vendor, "")).like(like),
                func.lower(func.coalesce(F.software_product, "")).like(like),
                func.lower(F.source_provider).like(like),
            )
        )
    if kinds:
        base.append(F.kind.in_(list(kinds)))
    if severities:
        base.append(func.lower(func.coalesce(F.severity, "")).in_([s.lower() for s in severities]))
    counts = {
        str(state): int(n or 0)
        for state, n in (await db.execute(select(F.state, func.count()).where(*base).group_by(F.state))).all()
    }
    where = [*base, F.state.in_(list(states))] if states else base
    total = int((await db.execute(select(func.count()).select_from(F).where(*where))).scalar() or 0)
    if sort in SORT_KEYS:
        column = _sort_column(sort)
        ordering = [column.desc() if order == "desc" else column.asc(), F.id.desc()]
    else:
        ordering = [_sort_column("state").asc(), F.last_seen_at.desc(), F.id.desc()]
    size = max(1, min(int(limit or 25), MAX_PAGE))
    rows = (
        (await db.execute(select(F).where(*where).order_by(*ordering).offset(max(0, int(offset))).limit(size)))
        .scalars()
        .all()
    )
    ids = {r.asset_id for r in rows if r.asset_id}
    names = (
        {i: str(n or "") for i, n in (await db.execute(select(A.id, A.name).where(A.id.in_(list(ids))))).all()}
        if ids
        else {}
    )
    return {
        "items": [
            ef.to_dict(r)
            | {
                "asset_id": str(r.asset_id) if r.asset_id else None,
                "asset_name": names.get(r.asset_id, "") if r.asset_id else "",
            }
            for r in rows
        ],
        "total": total,
        "offset": max(0, int(offset)),
        "limit": size,
        "counts": {state: counts.get(state, 0) for state in FINDING_STATES},
    }
