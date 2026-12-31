# SPDX-License-Identifier: Apache-2.0

"""The removal of the assets no source has seen for too long (#7459).

``asset_retention.remove_after_days`` (90 by default, on by default) is judged on the whole asset: its newest last
seen date across its sources. An asset older than that leaves the inventory, unless one of its records says it may
still be there (:func:`why_kept`):

- ``typed``: a person, a CSV or an agent wrote it;
- ``listed``: a source that lists what exists (cloud, code, CMDB, identity provider) still lists it. A quiet
  repository is not a gone one (#4210). A device manager, an EDR or a scanner goes on listing what it last saw
  long ago: there the date decides;
- ``undated``: a source gives no date for it. A platform XTM One feeds is no such source: it echoes the asset;
- ``not_looked``: its source did not look since (``source_looks.withheld``), so its silence proves nothing;
- ``seen_elsewhere``: its source gave a finding or a signal on it since, or its device is live under another record.

The records go through the inventory's own delete (``asset_records.delete_records``, origin ``retention``), so the
cases and findings of the asset end as those of one its source no longer returns, and the outbound syncs withdraw
what they had pushed. ``inventory/asset_retention.py`` holds how a removed asset comes back.

The pass goes asset by asset in batches, each under the inventory lock and committed, and resumes where its deadline
stopped it. One audit row says what a run removed; the change log holds every record.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset_record import OrganizationAssetRecord as Rec
from app.services.ctem.assets import live_devices, source_looks
from app.services.inventory import asset_retention
from app.services.inventory.asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.inventory.source_catalog import INVENTORY_SOURCES

logger = logging.getLogger(__name__)

#: The actor of the change log rows and of the audit row.
ACTOR = "asset-retention"
TYPED, LISTED, UNDATED, NOT_LOOKED, SEEN = "typed", "listed", "undated", "not_looked", "seen_elsewhere"
#: The source classes that list what exists, whenever it was last seen.
LISTING_CLASSES: frozenset[str] = frozenset({"cmdb", "cspm", "idp", "scm"})
#: The Filigran platforms: XTM One feeds them, so a record of theirs may be its own echo.
MODULES: frozenset[str] = frozenset(s.key for s in INVENTORY_SOURCES if s.module_route)
#: Assets judged, removed and committed together.
BATCH_SIZE = 200
#: Asset names the audit row carries.
NAMED = 50
#: How long a preview may judge, in seconds; past it the count is a lower bound.
PREVIEW_SECONDS = 5.0
_CURSOR_KEY, _LAST_KEY = "ctem:asset-removal:cursor", "ctem:asset-removal:last"
_CURSOR_SECONDS, _LAST_SECONDS = 2 * 24 * 3600, 90 * 24 * 3600


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Seen:
    """What :func:`why_kept` reads beside the records: the syncs, their sightings and the live devices."""

    syncs: Mapping[str, Any] = field(default_factory=dict)
    sightings: Mapping[str, datetime] = field(default_factory=dict)
    live: Mapping[str, live_devices.LiveRecord] = field(default_factory=dict)


def why_kept(records: Sequence[Any], seen: Seen, *, cutoff: datetime, now: datetime) -> str:
    """Why the asset of *records*, unseen since *cutoff*, stays in the inventory; empty when it goes (pure)."""
    from app.services.inventory.person_values import is_synced

    for record in records:
        if not is_synced({"source": record.source, "external_id": record.external_id}):
            return TYPED
        if record.missing_since is None:
            if BUILTIN_SOURCE_CLASSES.get(record.source) in LISTING_CLASSES:
                return LISTED
            if record.last_seen_at is None and record.source not in MODULES:
                return UNDATED
    own = [_utc(r.last_seen_at) for r in records if r.last_seen_at is not None and r.source not in MODULES]
    for record in records:
        if record.last_seen_at is None:
            continue
        at = _utc(record.last_seen_at)
        if record.source in MODULES and own and at <= max(own):
            continue  # an echo of a date another source gave
        sync = seen.syncs.get(record.sync_id)
        if sync is None or source_looks.withheld(sync, at, now):
            return NOT_LOOKED
        twin = live_devices.live_twin(record, seen.live, cutoff)
        if str(record.id) in seen.sightings or (twin is not None and _utc(twin.last_seen_at) >= cutoff):
            return SEEN
    return ""


async def _unseen_assets(
    db: AsyncSession, organization_id: uuid.UUID, cutoff: datetime, after: uuid.UUID | None, limit: int
) -> list[uuid.UUID]:
    """The next assets whose newest last seen date is before *cutoff*, in id order; one with no date is never here."""
    query = select(Rec.asset_id).where(Rec.organization_id == organization_id, Rec.asset_id.is_not(None))
    if after is not None:
        query = query.where(Rec.asset_id > after)
    query = query.group_by(Rec.asset_id).having(func.max(Rec.last_seen_at) < cutoff).order_by(Rec.asset_id)
    return [asset_id for asset_id in (await db.execute(query.limit(limit))).scalars() if asset_id is not None]


async def _records_of(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[Rec]]:
    out: dict[uuid.UUID, list[Rec]] = {}
    rows = await db.execute(
        select(Rec)
        .where(Rec.organization_id == organization_id, Rec.asset_id.in_(list(asset_ids)))
        .order_by(Rec.asset_id, Rec.id)
        .execution_options(populate_existing=True)
    )
    for record in rows.scalars():
        if record.asset_id is not None:
            out.setdefault(record.asset_id, []).append(record)
    return out


async def _judge(
    db: AsyncSession,
    organization_id: uuid.UUID,
    asset_ids: Collection[uuid.UUID],
    syncs: Mapping[str, Any],
    *,
    cutoff: datetime,
    now: datetime,
) -> tuple[list[list[Rec]], Counter[str]]:
    """The records of each asset of *asset_ids* that goes, and how many stay per reason."""
    assets = await _records_of(db, organization_id, asset_ids)
    records = [r for held in assets.values() for r in held]
    seen = Seen(
        syncs,
        await source_looks.sightings(db, organization_id, records, since=cutoff),
        await live_devices.live_devices(db, organization_id, records, since=cutoff),
    )
    going: list[list[Rec]] = []
    kept: Counter[str] = Counter()
    for held in assets.values():
        if any(r.last_seen_at is not None and _utc(r.last_seen_at) >= cutoff for r in held):
            continue  # seen again since the page was read
        why = why_kept(held, seen, cutoff=cutoff, now=now)
        if why:
            kept[why] += 1
        else:
            going.append(held)
    return going, kept


async def _syncs(db: AsyncSession) -> list[Any]:
    from app.models.organization_profile import OrganizationContextSync

    return list((await db.execute(select(OrganizationContextSync))).scalars())


def _pushed(syncs: Sequence[Any], asset_ids: Collection[uuid.UUID]) -> dict[str, list[tuple[str, str]]]:
    """Per asset id, the ids other platforms gave the asset when an outbound sync pushed it (pure)."""
    out: dict[str, list[tuple[str, str]]] = {}
    for sync in syncs:
        if sync.direction != "outbound" or sync.section != "assets":
            continue
        for asset_id in asset_ids:
            external_id = (sync.outbound_ids or {}).get(str(asset_id))
            if external_id:
                out.setdefault(str(asset_id), []).append((sync.source, str(external_id)[:200]))
    return out


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def _load(key: str) -> dict[str, Any] | None:
    try:
        value = json.loads(await (await _redis()).get(key) or "null")
    except Exception:  # no Redis: the run starts from the first asset
        return None
    return value if isinstance(value, dict) else None


async def _store(key: str, value: dict[str, Any] | None, seconds: int = 0) -> None:
    try:
        redis = await _redis()
        await (redis.delete(key) if value is None else redis.set(key, json.dumps(value), ex=seconds))
    except Exception:
        logger.debug("Asset removal: %s not kept, Redis unavailable", key)


def effective_days(stale_after_days: int, remove_after_days: int) -> int:
    """The age a removal applies: never before the asset is stale, even for ages saved before #7459 (pure)."""
    return max(remove_after_days, stale_after_days + 1)


async def last_run() -> dict[str, Any] | None:
    """What the last whole run did: ``at``, ``remove_after_days``, ``removed``, ``kept`` per reason."""
    return await _load(_LAST_KEY)


def _past(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


async def run(
    db: AsyncSession,
    organization_id: uuid.UUID,
    profile: Any,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
) -> dict[str, Any] | None:
    """Remove what the settings of *profile* say is gone, committed batch by batch; ``None`` when removal is off.

    Stopped at *deadline* (``time.monotonic()``) it answers ``complete`` False and the next call goes on from there.
    """
    settings = getattr(profile, "asset_retention", None)
    if settings is None:
        return None
    from app.services.inventory import asset_records

    begun = now or datetime.now(UTC)
    days = effective_days(int(profile.attack_surface.stale_after_days), int(settings.remove_after_days))
    syncs = await _syncs(db)
    sources = {s.source for s in syncs if s.section == "assets" and s.direction != "outbound"}
    if not settings.enabled:
        await asset_retention.tidy(db, organization_id, cutoff=None, sources=sources, now=begun)
        await db.commit()
        await _store(_CURSOR_KEY, None)
        return None
    cursor = await _load(_CURSOR_KEY)
    if cursor and (cursor.get("organization_id") != str(organization_id) or cursor.get("days") != days):
        cursor = None
    if cursor is None:
        cursor = {
            "organization_id": str(organization_id),
            "days": days,
            "at": begun.isoformat(),
            "after": None,
            "removed": 0,
            "kept": {},
            "sources": {},
            "names": [],
        }
        await asset_retention.tidy(db, organization_id, cutoff=begun - timedelta(days=days), sources=sources, now=begun)
        await db.commit()
    at = datetime.fromisoformat(cursor["at"])
    cutoff = at - timedelta(days=days)
    kept, by_source = Counter(cursor["kept"]), Counter(cursor["sources"])
    complete = False
    while not _past(deadline):
        after = uuid.UUID(cursor["after"]) if cursor["after"] else None
        page = await _unseen_assets(db, organization_id, cutoff, after, BATCH_SIZE)
        if not page:
            complete = True
            break
        # Judged under the lock of the inventory writes: a sync that sees the asset again is before or after.
        await asset_records.lock_organization(db, organization_id)
        going, stay = await _judge(db, organization_id, page, {str(s.id): s for s in syncs}, cutoff=cutoff, now=begun)
        records = [r for held in going for r in held]
        if records:
            names = [held[0].name for held in going]
            per_source = Counter(r.source for r in records)
            pushed = _pushed(syncs, [held[0].asset_id for held in going if held[0].asset_id is not None])
            await asset_retention.mark_removed(db, organization_id, records, pushed=pushed, at=begun)
            await asset_records.delete_records(
                db, organization_id, [r.id for r in records], origin=asset_retention.ORIGIN, actor=ACTOR
            )
            cursor["removed"] += len(going)
            cursor["names"] = [*cursor["names"], *names][:NAMED]
            by_source += per_source
        kept += stay
        cursor |= {"after": str(page[-1]), "kept": dict(kept), "sources": dict(by_source)}
        await db.commit()
        await _store(_CURSOR_KEY, cursor, _CURSOR_SECONDS)
    out = {
        "at": cursor["at"],
        "remove_after_days": days,
        "removed": cursor["removed"],
        "records": dict(by_source),
        "kept": dict(kept),
        "complete": complete,
    }
    if complete:
        if out["removed"]:
            await _audit(db, out, cursor["names"])
            await db.commit()
        await _store(_LAST_KEY, out, _LAST_SECONDS)
        await _store(_CURSOR_KEY, None)
    return out


async def _audit(db: AsyncSession, out: Mapping[str, Any], names: Sequence[str]) -> None:
    """The one audit row of a run that removed something."""
    from app.services.audit import log_system_audit
    from app.services.run_retention import _audit_anchor

    anchor = await _audit_anchor(db)
    if anchor is None:
        logger.warning("Asset removal: %d asset(s) removed and no administrator to audit it on", out["removed"])
        return
    await log_system_audit(
        db,
        actor=ACTOR,
        anchor_user_id=anchor,
        action="retention_purge",
        entity_type="asset",
        summary=(
            f"Removed {out['removed']} asset(s) no source had seen for {out['remove_after_days']} days "
            "from the inventory"
        ),
        details={**out, "assets": list(names)},
    )


async def preview(
    db: AsyncSession, organization_id: uuid.UUID, *, stale_after_days: int, remove_after_days: int
) -> dict[str, Any]:
    """What two ages would do to the inventory as it stands: the stale assets, and those a run would remove.

    ``complete`` False: the count of the assets to remove is a lower bound (:data:`PREVIEW_SECONDS`).
    """
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=effective_days(stale_after_days, remove_after_days))
    stale = (
        select(Rec.asset_id)
        .where(Rec.organization_id == organization_id, Rec.asset_id.is_not(None))
        .group_by(Rec.asset_id)
        .having(func.max(Rec.last_seen_at) < now - timedelta(days=stale_after_days))
        .subquery()
    )
    stale_count = int((await db.execute(select(func.count()).select_from(stale))).scalar() or 0)
    syncs = {str(s.id): s for s in await _syncs(db)}
    deadline = time.monotonic() + PREVIEW_SECONDS
    kept: Counter[str] = Counter()
    going = 0
    after: uuid.UUID | None = None
    complete = True
    while page := await _unseen_assets(db, organization_id, cutoff, after, BATCH_SIZE):
        gone, stay = await _judge(db, organization_id, page, syncs, cutoff=cutoff, now=now)
        going += len(gone)
        kept += stay
        after = page[-1]
        if _past(deadline):
            complete = False
            break
    return {"stale": stale_count, "to_remove": going, "kept": dict(kept), "complete": complete}
