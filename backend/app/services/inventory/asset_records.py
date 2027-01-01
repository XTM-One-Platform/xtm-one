# SPDX-License-Identifier: Apache-2.0

"""The asset records of the organization context, the source of truth of the Inventory (#1543).

Every writer of assets and asset groups goes through this module: the form and
the REST API (one row, a bulk delete), the agent row tools, the syncs and the
imports (batches by ``(source, external_id)``, :func:`remove_gone` by set
difference). A write touches the rows it names, logs them in
``organization_asset_changes`` and refreshes the canonical store
(``organization_asset_store``) for the identity cluster of those rows only,
never the whole organization:

- :func:`identity_closure` collects the records that can change asset with the
  write: the touched records, the records of their current assets, every record
  sharing a strong key with one of them (``organization_asset_identifiers``,
  one indexed lookup per round), the EDR records and OpenAEV assets linked by a
  reference (#6627) and the records an administrator's merge or split names
  with one of them, until nothing new joins.
- :func:`refresh_clusters` runs the identity engine on that closure, replaces
  its canonical assets (an asset whose canonical key is unchanged keeps its id)
  and recomputes the weak-key hints (an IP shared with another asset) of the
  assets it wrote and of their neighbours. The software entity is derived again,
  from the whole organization, only when one of the assets replaced or written
  has software (#6822). The answer equals a full
  :func:`rebuild_from_records` (``tests/test_organization_asset_records_postgres.py``
  checks it on random writes).

The first touch of an organization imports its profile rows
(:func:`ensure_records`): the migration backfills nothing.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core.failures import FailureKind, failure
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.models.organization_asset_record import (
    OrganizationAssetChange,
    OrganizationAssetGroup,
    OrganizationAssetGroupMember,
    OrganizationAssetIdentifier,
    OrganizationAssetImport,
    OrganizationAssetRecord,
    OrganizationPrimaryAssetLink,
)
from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_retention, person_values
from app.services.inventory import asset_store as store

logger = logging.getLogger(__name__)

#: The most records one closure refreshes; past it the organization is rebuilt whole.
MAX_CLOSURE = 5000
#: The most rows one batch write or bulk delete takes.
MAX_BATCH = 10_000
#: The most values one ``IN`` list carries: a row-value ``IN`` of a whole batch
#: exceeds PostgreSQL's expression stack depth (#2184).
IN_CHUNK = 1000
#: Keys of a row that are columns, not fields.
_PROVENANCE = ("source", "external_id", "sync_id")
#: The source of a membership the record's own ``group`` field gives.
MEMBERSHIP_FROM_RECORD = "record"
#: How long a writer waits for the organization's asset lock before it answers busy (#4190).
LOCK_WAIT_SECONDS = 20.0
#: Between two tries of the lock while another writer holds it.
LOCK_POLL_SECONDS = 0.5
#: The busy answer, one text for the agent tools, the API and the sync's result.
BUSY_MESSAGE = "another writer of this organization's assets is running; retry later, after it ends"
#: Namespace of the ids a hand row gets (uuid5 of organization, position and name: a re-run gives the same id).
_HAND_NAMESPACE = uuid.UUID("5d0f6c2e-1543-4c1e-9a43-2f9b0e8a1543")


class RecordError(ValueError):
    """A row write the API answers 422 (a bad field, a synced field changed by hand, a missing group)."""


class OrganizationAssetsBusyError(RuntimeError):
    """Another writer held the organization's asset lock past :data:`LOCK_WAIT_SECONDS` (#4190).

    Never a cancelled statement: the lock is polled with ``pg_try_advisory_xact_lock``, so the
    wait never runs under the statement timeout. Raised with its kind, so the sync's
    :func:`app.services.inventory.sync.is_transient` retries it within the hour.
    """

    def __init__(self, organization_id: uuid.UUID | None = None) -> None:
        super().__init__(failure(BUSY_MESSAGE, FailureKind.STORE))
        self.organization_id = organization_id


class StaleRowError(RecordError):
    """``If-Match`` names a row version that moved since (the API answers 409)."""


class RecordNotFoundError(RecordError):
    """The row is not one of this organization's (the API answers 404)."""


@dataclass
class WriteResult:
    """What a write did: the records created, updated, removed and left as they were."""

    created: list[uuid.UUID] = field(default_factory=list)
    updated: list[uuid.UUID] = field(default_factory=list)
    removed: list[uuid.UUID] = field(default_factory=list)
    unchanged: int = 0
    #: Rows left out because their asset was removed as unseen and was not seen since (#7459).
    still_unseen: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "created": len(self.created),
            "updated": len(self.updated),
            "removed": len(self.removed),
            "unchanged": self.unchanged,
        }


def _now() -> datetime:
    return datetime.now(UTC)


def _as_map(rows: Iterable[Any]) -> dict[Any, Any]:
    """Two-column result rows as a dict (first column -> second)."""
    return {row[0]: row[1] for row in rows}


def _key(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


# ── Rows <-> records ──────────────────────────────────────────────────


#: Most inline software entries one record keeps (a source's own list; an SBOM is a document of its own).
MAX_INLINE_SOFTWARE = 2000


def validate_asset(row: Mapping[str, Any]) -> dict[str, Any]:
    """*row* as the profile's ``AssetEntry`` would store it (``RecordError`` on a bad field).

    The inline ``software`` a source writes on its row (vendor, product,
    version, ``bundled_in``, ``depends_on``...) is not an ``AssetEntry`` field:
    it is kept on the record as it came, as the store before #1543 read it
    from the raw profile row, so the installations and dependency edges of a
    record match a full rebuild.
    """
    from pydantic import ValidationError

    from app.services.organization.profile import (
        CRITICALITY_DERIVED,
        SERVER_FROM_OS,
        SET_BY_PERSON,
        SUBCATEGORY_GUESSED,
        AssetEntry,
    )

    data = dict(row)
    software = data.pop("software", None)
    for listed in ("mac", "ip"):
        if isinstance(data.get(listed), str):  # one address as a source writes it, read as the list of one
            data[listed] = [data[listed]]
    try:
        value = AssetEntry.model_validate(data).model_dump(mode="json")
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ())) or "asset"
        raise RecordError(f"{where}: {first.get('msg', 'invalid value')}") from None
    # Left out when empty: a record stored before #7321, #7355 or #7380 is no changed row at its next sync.
    for name in (CRITICALITY_DERIVED, SET_BY_PERSON, SUBCATEGORY_GUESSED, SERVER_FROM_OS, "description"):
        if not value[name]:
            del value[name]
    if isinstance(software, list):
        kept = [store._jsonable(dict(s)) for s in software[:MAX_INLINE_SOFTWARE] if isinstance(s, Mapping)]
        if kept:
            value["software"] = kept
    return value


def validate_group(row: Mapping[str, Any]) -> dict[str, Any]:
    """*row* as the profile's ``AssetGroupEntry`` would store it (``RecordError`` on a bad field)."""
    from pydantic import ValidationError

    from app.services.organization.profile import AssetGroupEntry

    try:
        return AssetGroupEntry.model_validate(dict(row)).model_dump(mode="json")
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ())) or "asset group"
        raise RecordError(f"{where}: {first.get('msg', 'invalid value')}") from None


def hand_external_id(organization_id: uuid.UUID, position: int, name: str) -> str:
    """The id of a row typed by hand (no ``external_id``): stable for the same organization, position and name."""
    return str(uuid.uuid5(_HAND_NAMESPACE, f"{organization_id}:{position}:{_key(name)}"))


def _columns(value: Mapping[str, Any]) -> dict[str, Any]:
    """The record's columns from a validated asset *value*."""
    fields = {k: v for k, v in value.items() if k not in _PROVENANCE}
    return {
        "source": (str(value.get("source") or "manual").strip().lower() or "manual")[:80],
        "external_id": str(value.get("external_id") or "")[:200],
        "sync_id": str(value.get("sync_id") or "")[:64],
        "name": str(value.get("name") or "")[:200],
        "name_key": _key(value.get("name"))[:200],
        "category": str(value.get("category") or "generic_asset")[:40],
        "criticality": str(value.get("criticality") or "unknown")[:20],
        "environment": str(value.get("environment") or "")[:20],
        "internet_facing": str(value.get("internet_facing") or "unknown")[:10],
        "asset_owner": str(value.get("asset_owner") or "")[:200],
        "group_key": _key(value.get("group"))[:200],
        "fields": fields,
        "last_seen_at": identity._row_last_seen(value.get("last_seen")),
    }


def record_row(record: OrganizationAssetRecord) -> dict[str, Any]:
    """The record as a profile ``assets_exposure`` row (what the readers and the compat GET answer)."""
    return {
        **(record.fields or {}),
        "source": record.source,
        "external_id": record.external_id,
        "sync_id": record.sync_id,
    }


def record_out(record: OrganizationAssetRecord) -> dict[str, Any]:
    """The record as the row API answers it: the row, its id, asset, version and audit columns."""
    return {
        **record_row(record),
        "id": str(record.id),
        "asset_id": str(record.asset_id) if record.asset_id else None,
        "row_version": record.row_version,
        "created_by": record.created_by,
        "updated_by": record.updated_by,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


def group_row(group: OrganizationAssetGroup) -> dict[str, Any]:
    return {**(group.fields or {}), "source": group.source, "external_id": group.external_id, "sync_id": group.sync_id}


def group_out(group: OrganizationAssetGroup) -> dict[str, Any]:
    return {
        **group_row(group),
        "id": str(group.id),
        "row_version": group.row_version,
        "unresolved_members": int(group.unresolved_members or 0),
        "members_synced_at": group.members_synced_at.isoformat() if group.members_synced_at else None,
    }


def _source_record(record: OrganizationAssetRecord) -> identity.SourceRecord:
    return identity.section_record("assets", record_row(record))


def identifier_rows(row: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The normalised ``(kind, value)`` identity keys of an asset *row*, every kind (strong and weak)."""
    out: list[tuple[str, str]] = []
    for kind, values in identity._asset_ids(row).items():
        for value in values:
            key = identity.normalize_identifier(kind, value)
            if key and (kind, key) not in out:
                out.append((kind, key))
    return out


# ── The change log ────────────────────────────────────────────────────


def _diff(before: Mapping[str, Any], after: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    return {k: before.get(k) for k in changed}, {k: after.get(k) for k in changed}


def _log(
    db: AsyncSession,
    organization_id: uuid.UUID,
    entity: str,
    entity_id: uuid.UUID,
    op: str,
    *,
    origin: str,
    actor: str,
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
) -> None:
    db.add(
        OrganizationAssetChange(
            organization_id=organization_id,
            entity=entity,
            entity_id=entity_id,
            op=op,
            origin=origin[:80],
            actor=actor[:120],
            before=dict(before) if before is not None else None,
            after=dict(after) if after is not None else None,
        )
    )


# ── The first touch: the profile rows move into the records ──────────


async def _lock(db: AsyncSession, organization_id: uuid.UUID) -> None:
    """The organization's write lock (the asset store's key): writers of one organization run one at a time.

    Polled with ``pg_try_advisory_xact_lock`` (re-entrant in the transaction) for at most
    :data:`LOCK_WAIT_SECONDS`, then :class:`OrganizationAssetsBusyError` (#4190): a blocking
    ``pg_advisory_xact_lock`` waited under the statement timeout and ended as a cancelled statement.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LOCK_WAIT_SECONDS
    while not await try_lock_organization(db, organization_id):
        if loop.time() >= deadline:
            raise OrganizationAssetsBusyError(organization_id)
        await asyncio.sleep(LOCK_POLL_SECONDS)


async def lock_organization(db: AsyncSession, organization_id: uuid.UUID) -> None:
    """Take the organization's write lock for the transaction of *db*, waiting for it without a bound.

    For a background writer whose transaction carries its own statement timeout (the upgrade
    rebuild, #4138); a request or a sync takes :func:`_lock`, bounded by :data:`LOCK_WAIT_SECONDS`.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"organization_assets:{organization_id}"}
    )


async def try_lock_organization(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Take the organization's write lock for the transaction of *db* if it is free; never wait (#4138)."""
    return bool(
        (
            await db.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"),
                {"k": f"organization_assets:{organization_id}"},
            )
        ).scalar()
    )


async def is_imported(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    return (
        await db.execute(
            select(OrganizationAssetImport.organization_id).where(
                OrganizationAssetImport.organization_id == organization_id
            )
        )
    ).scalar() is not None


async def ensure_records(db: AsyncSession, organization_id: uuid.UUID | None = None) -> uuid.UUID | None:
    """Import the organization's profile rows into the records once; answer the organization id.

    ``None`` names the primary organization; no profile and no organization
    answers ``None``. The import reads the current profile version's
    ``assets_exposure``, ``asset_groups`` and primary assets' ``asset_names``,
    writes one ``import`` change, then builds the canonical store from the
    records. The caller commits.
    """
    from app.services.organization.profile import current_version, profile_json

    version = await current_version(db, organization_id)
    org = version.organization_id if version is not None else organization_id
    if org is None:
        return None
    if await is_imported(db, org):
        await _catch_up(db, org, version)
        return org
    await _lock(db, org)
    if await is_imported(db, org):  # another writer imported while this one waited
        await _catch_up(db, org, version)
        return org
    # The whole profile: its primary assets live in the inventory table since #5251 S4b.
    profile = profile_json(version) if version is not None else {}
    groups: list[dict[str, Any]] = []
    for position, raw in enumerate(profile.get("asset_groups") or []):
        if not isinstance(raw, Mapping):
            continue
        try:
            value = validate_group(raw)
        except RecordError:
            continue  # a stored row that no longer parses stays in the profile history
        if not value["external_id"]:
            value["external_id"] = hand_external_id(org, position, value["name"])
        groups.append(value)
    for value in groups:
        db.add(
            OrganizationAssetGroup(
                organization_id=org,
                source=value["source"],
                external_id=value["external_id"],
                sync_id=value["sync_id"],
                name=value["name"],
                name_key=_key(value["name"])[:200],
                fields={k: v for k, v in value.items() if k not in _PROVENANCE},
                created_by="import",
                updated_by="import",
            )
        )
    await db.flush()
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for position, raw in enumerate(profile.get("assets_exposure") or []):
        if not isinstance(raw, Mapping):
            continue
        try:
            value = validate_asset(raw)
        except RecordError:
            continue
        if not value["external_id"]:
            value["external_id"] = hand_external_id(org, position, value["name"])
        ref = (value["source"], value["external_id"])
        if ref in seen:
            continue  # the unique key keeps the first, as the store's sources did
        seen.add(ref)
        rows.append(value)
    await _insert_records(db, org, rows, actor="import")
    await _link_primary_assets(db, org, profile.get("primary_assets") or [])
    db.add(OrganizationAssetImport(organization_id=org, profile_version=int(version.version) if version else 0))
    _log(
        db,
        org,
        "record",
        org,
        "import",
        origin="profile",
        actor="import",
        before=None,
        after={"profile_version": int(version.version) if version else 0, "assets": len(rows), "groups": len(groups)},
    )
    await db.flush()
    await rebuild_from_records(db, org, locked=True)
    return org


class _ProfileLists:
    """The asset and group lists of a stored profile JSON, as :func:`apply_profile_lists` reads a profile model."""

    def __init__(self, profile: Mapping[str, Any] | None) -> None:
        data = profile or {}
        self.assets_exposure = [r for r in data.get("assets_exposure") or [] if isinstance(r, Mapping)]
        self.asset_groups = [g for g in data.get("asset_groups") or [] if isinstance(g, Mapping)]


async def imported_version(db: AsyncSession, organization_id: uuid.UUID) -> int:
    """The profile version the records last took the lists of (0: none yet)."""
    found = (
        await db.execute(
            select(OrganizationAssetImport.profile_version).where(
                OrganizationAssetImport.organization_id == organization_id
            )
        )
    ).scalar()
    return int(found or 0)


async def mark_version(db: AsyncSession, organization_id: uuid.UUID, profile_version: int) -> None:
    await db.execute(
        update(OrganizationAssetImport)
        .where(OrganizationAssetImport.organization_id == organization_id)
        .values(profile_version=profile_version)
    )


async def _catch_up(db: AsyncSession, organization_id: uuid.UUID, version: Any) -> None:
    """Apply a profile version the records never saw (one written straight to the table) as row writes.

    ``save_version`` marks the version it writes, so a save through the
    service costs one indexed read here; only a version inserted by another
    path (a restore of an old release, a test) is diffed against the records.
    """
    if version is None or int(version.version) <= await imported_version(db, organization_id):
        return
    await _lock(db, organization_id)
    if int(version.version) <= await imported_version(db, organization_id):
        return
    await mark_version(db, organization_id, int(version.version))
    stored = version.profile if isinstance(version.profile, Mapping) else {}
    if "assets_exposure" not in stored and "asset_groups" not in stored:
        # #5251 S4a: a profile JSON without the lists holds no rows to apply; the records stay as they are.
        return
    await apply_profile_lists(db, organization_id, _ProfileLists(stored), origin="profile", actor="import")


async def _insert_records(
    db: AsyncSession, organization_id: uuid.UUID, rows: Sequence[Mapping[str, Any]], *, actor: str
) -> list[OrganizationAssetRecord]:
    """Insert validated asset *rows* as records with their identifiers and memberships (no log, no refresh)."""
    records: list[OrganizationAssetRecord] = []
    for value in rows:
        record = OrganizationAssetRecord(
            id=uuid.uuid4(), organization_id=organization_id, created_by=actor, updated_by=actor, **_columns(value)
        )
        db.add(record)
        records.append(record)
    await db.flush()
    await _write_identifiers(db, organization_id, records)
    await _write_memberships(db, organization_id, records)
    return records


async def _write_identifiers(
    db: AsyncSession, organization_id: uuid.UUID, records: Sequence[OrganizationAssetRecord]
) -> None:
    if not records:
        return
    await db.execute(
        delete(OrganizationAssetIdentifier).where(OrganizationAssetIdentifier.record_id.in_([r.id for r in records]))
    )
    for record in records:
        for kind, value in identifier_rows(record_row(record)):
            db.add(
                OrganizationAssetIdentifier(
                    organization_id=organization_id, record_id=record.id, kind=kind, value=value
                )
            )
    await db.flush()


async def _write_memberships(
    db: AsyncSession, organization_id: uuid.UUID, records: Sequence[OrganizationAssetRecord]
) -> None:
    """The ``record`` memberships of *records*: each in the group its ``group`` field names, when it exists.

    Memberships another source wrote (a person, a group sync) are left as they are.
    """
    if not records:
        return
    ids = [r.id for r in records]
    member = OrganizationAssetGroupMember
    await db.execute(delete(member).where(member.record_id.in_(ids), member.source == MEMBERSHIP_FROM_RECORD))
    wanted = {r.group_key for r in records if r.group_key}
    if not wanted:
        return
    groups = _as_map(
        (
            await db.execute(
                select(OrganizationAssetGroup.name_key, OrganizationAssetGroup.id).where(
                    OrganizationAssetGroup.organization_id == organization_id,
                    OrganizationAssetGroup.name_key.in_(wanted),
                )
            )
        ).all()
    )
    pairs = [(groups[r.group_key], r.id) for r in records if r.group_key in groups]
    taken: set[tuple[uuid.UUID, uuid.UUID]] = set()
    # By IN_CHUNK pairs: a row-value IN of a whole 10,000-row batch exceeds
    # PostgreSQL's expression stack depth (StatementTooComplex, #2184).
    for start in range(0, len(pairs), IN_CHUNK):
        taken |= {
            (g, r)
            for g, r in (
                await db.execute(
                    select(member.group_id, member.record_id).where(
                        tuple_(member.group_id, member.record_id).in_(pairs[start : start + IN_CHUNK])
                    )
                )
            ).all()
        }
    for group_id, record_id in pairs:
        if (group_id, record_id) not in taken:  # another source already holds it: that row stays
            db.add(member(group_id=group_id, record_id=record_id, source=MEMBERSHIP_FROM_RECORD))
    await db.flush()


async def group_member_counts(db: AsyncSession, organization_id: uuid.UUID) -> dict[uuid.UUID, int]:
    """Distinct canonical assets per group (records merged into one asset count once)."""
    member, rec = OrganizationAssetGroupMember, OrganizationAssetRecord
    rows = (
        await db.execute(
            select(member.group_id, func.count(func.distinct(func.coalesce(rec.asset_id, rec.id))))
            .join(rec, rec.id == member.record_id)
            .where(rec.organization_id == organization_id)
            .group_by(member.group_id)
        )
    ).all()
    return {g: int(n) for g, n in rows}


@dataclass
class MembershipResult:
    """What one group membership sync wrote: rows added and removed, members the inventory lacks."""

    added: int = 0
    removed: int = 0
    unresolved: int = 0
    groups: int = 0


async def sync_group_members(
    db: AsyncSession,
    organization_id: uuid.UUID,
    source: str,
    members: Mapping[str, Sequence[str]],
    *,
    member_source: str,
    sync_id: str = "",
) -> MembershipResult:
    """Set the memberships *source* owns in its groups to the members it answered (#1556).

    *members* maps a group's ``external_id`` in *source* to the ``external_id``
    of its member assets in *member_source* (a dynamic group: its resolved
    members), read whole; a group missing from it is left untouched. A member
    binds to the record of *member_source* with that id, so it lands on the
    merged asset whatever source created it, or, named by its directory device id (#7442), to the
    record of *member_source* of the asset holding that id; one no record holds is counted on
    the group (``unresolved_members``), never dropped silently. Only the rows
    *source* wrote change: a hand membership or a record's own ``group`` stays.
    """
    result = MembershipResult()
    if not members:
        return result
    groups = _as_map(
        (
            await db.execute(
                select(OrganizationAssetGroup.external_id, OrganizationAssetGroup.id).where(
                    OrganizationAssetGroup.organization_id == organization_id,
                    OrganizationAssetGroup.source == source,
                    OrganizationAssetGroup.external_id.in_(list(members)),
                )
            )
        ).all()
    )
    wanted_ids = sorted({str(m) for external_id in groups for m in members[external_id] if str(m)})
    records: dict[str, uuid.UUID] = {}
    for start in range(0, len(wanted_ids), 1000):
        records.update(
            _as_map(
                (
                    await db.execute(
                        select(OrganizationAssetRecord.external_id, OrganizationAssetRecord.id).where(
                            OrganizationAssetRecord.organization_id == organization_id,
                            OrganizationAssetRecord.source == member_source,
                            OrganizationAssetRecord.external_id.in_(wanted_ids[start : start + 1000]),
                        )
                    )
                ).all()
            )
        )
    records |= await _members_by_device_id(
        db, organization_id, member_source, [m for m in wanted_ids if m not in records]
    )
    member = OrganizationAssetGroupMember
    now = datetime.now(UTC)
    for external_id, group_id in groups.items():
        named = list(dict.fromkeys(str(m) for m in members[external_id] if str(m)))
        wanted = {records[m] for m in named if m in records}
        stored = {
            r: s
            for r, s in (
                await db.execute(select(member.record_id, member.source).where(member.group_id == group_id))
            ).all()
        }
        gone = [r for r, s in stored.items() if s == source and r not in wanted]
        if gone:
            await db.execute(delete(member).where(member.group_id == group_id, member.record_id.in_(gone)))
        for record_id in wanted:
            if record_id not in stored:
                db.add(member(group_id=group_id, record_id=record_id, source=source, sync_id=sync_id[:64]))
                result.added += 1
            elif stored[record_id] == source:
                await db.execute(
                    update(member)
                    .where(member.group_id == group_id, member.record_id == record_id, member.sync_id != sync_id[:64])
                    .values(sync_id=sync_id[:64])
                )
        unresolved = len([m for m in named if m not in records])
        await db.execute(
            update(OrganizationAssetGroup)
            .where(OrganizationAssetGroup.id == group_id)
            .values(unresolved_members=unresolved, members_synced_at=now)
        )
        result.removed += len(gone)
        result.unresolved += unresolved
        result.groups += 1
    await db.flush()
    return result


async def _members_by_device_id(
    db: AsyncSession, organization_id: uuid.UUID, member_source: str, named: Sequence[str]
) -> dict[str, uuid.UUID]:
    """Per directory device id of *named*, the record of *member_source* on the one asset that holds it (#7442).

    Another source knows the device id of a machine *member_source* lists without it. An id two assets hold, or an
    asset with no record of *member_source*, answers nothing.
    """
    ident, rec = OrganizationAssetIdentifier, OrganizationAssetRecord
    asset_of: dict[str, set[uuid.UUID]] = {}
    for start in range(0, len(named), IN_CHUNK):
        rows = await db.execute(
            select(ident.value, rec.asset_id)
            .join(rec, rec.id == ident.record_id)
            .where(
                ident.organization_id == organization_id,
                ident.kind == "device_id",
                ident.value.in_(named[start : start + IN_CHUNK]),
                rec.asset_id.is_not(None),
            )
            .distinct()
        )
        for value, asset_id in rows.all():
            if asset_id is not None:
                asset_of.setdefault(value, set()).add(asset_id)
    single = {value: next(iter(held)) for value, held in asset_of.items() if len(held) == 1}
    assets = sorted(set(single.values()))
    record_of: dict[uuid.UUID, uuid.UUID] = {}
    for start in range(0, len(assets), IN_CHUNK):
        found = await db.execute(
            select(rec.asset_id, rec.id)
            .where(
                rec.organization_id == organization_id,
                rec.source == member_source,
                rec.asset_id.in_(assets[start : start + IN_CHUNK]),
            )
            .order_by(rec.last_seen_at.asc().nulls_first(), rec.external_id)
        )
        record_of.update({asset_id: record_id for asset_id, record_id in found.all() if asset_id is not None})
    return {value: record_of[asset_id] for value, asset_id in single.items() if asset_id in record_of}


GROUP_MEMBERS_PAGE_MAX = 1000
"""Largest member page a caller shows; it may ask for one row more to tell a last page."""


async def group_members(
    db: AsyncSession,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    limit: int = 100,
    after: tuple[str, uuid.UUID] | None = None,
) -> list[tuple[OrganizationAssetRecord, str]]:
    """One keyset page of a group's member records with who put each there, by name then id.

    Pass the last ``(name_key, id)`` as *after*; served by the members' primary
    key and the records' ``(organization_id, name_key)`` order. *limit* is capped
    at ``GROUP_MEMBERS_PAGE_MAX + 1`` so a caller showing the largest page can
    still read the one extra row that says another page exists.
    """
    member, rec = OrganizationAssetGroupMember, OrganizationAssetRecord
    query = (
        select(rec, member.source)
        .join(member, member.record_id == rec.id)
        .where(member.group_id == group_id, rec.organization_id == organization_id)
    )
    if after is not None:
        query = query.where(or_(rec.name_key > after[0], and_(rec.name_key == after[0], rec.id > after[1])))
    query = query.order_by(rec.name_key, rec.id).limit(max(1, min(limit, GROUP_MEMBERS_PAGE_MAX + 1)))
    return [(r, str(s)) for r, s in (await db.execute(query)).all()]


async def record_groups(
    db: AsyncSession, organization_id: uuid.UUID, record_ids: Sequence[uuid.UUID]
) -> list[dict[str, str]]:
    """The groups the given records belong to (an asset's records), each once, by name."""
    if not record_ids:
        return []
    member, grp = OrganizationAssetGroupMember, OrganizationAssetGroup
    rows = (
        await db.execute(
            select(grp.id, grp.name, grp.source, member.source)
            .join(member, member.group_id == grp.id)
            .where(grp.organization_id == organization_id, member.record_id.in_(list(record_ids)))
            .order_by(grp.name_key, grp.id)
        )
    ).all()
    out: dict[uuid.UUID, dict[str, str]] = {}
    for group_id, name, group_source, via in rows:
        out.setdefault(group_id, {"id": str(group_id), "name": str(name), "source": str(group_source), "via": str(via)})
    return list(out.values())


async def _link_primary_assets(db: AsyncSession, organization_id: uuid.UUID, pa_rows: Iterable[Any]) -> None:
    """The primary assets' ``asset_names`` as links to the records and groups of those names."""
    for pa_row in pa_rows:
        if not isinstance(pa_row, Mapping):
            continue
        await set_primary_asset_links(
            db, organization_id, str(pa_row.get("name") or ""), pa_row.get("asset_names") or []
        )


async def set_primary_asset_links(
    db: AsyncSession, organization_id: uuid.UUID, primary_asset: str, names: Iterable[Any]
) -> list[str]:
    """Replace the links of *primary_asset* with the records and groups *names* name; answer the names found none.

    A person's write (#1591): the manual links are replaced; a link a sync wrote
    (``source`` opencrq or rule) whose record *names* leaves out is marked
    ``removed``, so the sync never adds it back, and one *names* keeps is kept
    (restored if it was removed). Manual wins over the sync either way.
    """
    primary_asset_key = _key(primary_asset)[:200]
    if not primary_asset_key:
        return []
    await db.execute(
        delete(OrganizationPrimaryAssetLink).where(
            OrganizationPrimaryAssetLink.organization_id == organization_id,
            OrganizationPrimaryAssetLink.primary_asset_key == primary_asset_key,
            OrganizationPrimaryAssetLink.source == "manual",
        )
    )
    keys = {_key(n)[:200]: str(n) for n in names if _key(n)}
    synced = list(
        (
            await db.execute(
                select(OrganizationPrimaryAssetLink).where(
                    OrganizationPrimaryAssetLink.organization_id == organization_id,
                    OrganizationPrimaryAssetLink.primary_asset_key == primary_asset_key,
                    OrganizationPrimaryAssetLink.source != "manual",
                )
            )
        ).scalars()
    )
    if not keys:
        for link in synced:
            link.removed = True
        await db.flush()
        return []
    groups = (
        await db.execute(
            select(OrganizationAssetGroup.name_key, OrganizationAssetGroup.id).where(
                OrganizationAssetGroup.organization_id == organization_id, OrganizationAssetGroup.name_key.in_(keys)
            )
        )
    ).all()
    records = (
        await db.execute(
            select(OrganizationAssetRecord.name_key, OrganizationAssetRecord.id).where(
                OrganizationAssetRecord.organization_id == organization_id, OrganizationAssetRecord.name_key.in_(keys)
            )
        )
    ).all()
    found: set[str] = set()
    kept_records = {record_id for _name_key, record_id in records}
    synced_records = {link.record_id for link in synced if link.record_id is not None}
    for link in synced:
        link.removed = link.record_id not in kept_records
    for name_key, group_id in groups:
        found.add(name_key)
        db.add(
            OrganizationPrimaryAssetLink(
                organization_id=organization_id, primary_asset_key=primary_asset_key, group_id=group_id
            )
        )
    for name_key, record_id in records:
        found.add(name_key)
        if record_id in synced_records:
            continue  # the synced link stands for it, kept above
        db.add(
            OrganizationPrimaryAssetLink(
                organization_id=organization_id, primary_asset_key=primary_asset_key, record_id=record_id
            )
        )
    await db.flush()
    return [keys[k] for k in keys if k not in found]


def _link_entry(link: OrganizationPrimaryAssetLink) -> dict[str, Any]:
    """A primary-asset link as the change log keeps it: all it takes to write it again."""
    return {
        "primary_asset_key": link.primary_asset_key,
        "record_id": str(link.record_id) if link.record_id else None,
        "group_id": str(link.group_id) if link.group_id else None,
        "source": link.source,
        "external_id": link.external_id,
        "roles": list(link.roles or []),
        "inherited_needs": dict(link.inherited_needs or {}),
        "via": link.via,
        "removed": bool(link.removed),
    }


def _kept_link(held: OrganizationPrimaryAssetLink, moved: OrganizationPrimaryAssetLink) -> OrganizationPrimaryAssetLink:
    """Which of two links of one record or group and source stays: a removed synced link, else a live one."""
    if held.removed == moved.removed:
        return held
    wanted = held.source != "manual"
    return held if held.removed is wanted else moved


async def rekey_primary_asset_links(
    db: AsyncSession,
    organization_id: uuid.UUID,
    moves: Mapping[str, str],
    removed: Iterable[str],
    *,
    actor: str = "",
) -> None:
    """The links follow a profile save (#6629), whatever their source; the caller commits.

    *moves* (previous key -> new key) re-keys the links of the renamed primary assets, all read
    before any is written, so two that swap names swap their links; *removed* are the keys whose
    links are deleted. A moved link meeting one of the same record or group and source under the
    new key leaves one of the two (:func:`_kept_link`). Every link moved or deleted is one entry of
    the change log (entity ``link``).
    """
    gone = set(removed)
    keys = gone | set(moves) | set(moves.values())
    if not keys:
        return
    link = OrganizationPrimaryAssetLink
    rows = list(
        (
            await db.execute(
                select(link)
                .where(link.organization_id == organization_id, link.primary_asset_key.in_(sorted(keys)))
                .order_by(link.created_at, link.id)
            )
        ).scalars()
    )
    before = {row.id: _link_entry(row) for row in rows}
    drop: list[OrganizationPrimaryAssetLink] = []
    moving: list[OrganizationPrimaryAssetLink] = []
    held: dict[tuple[str, uuid.UUID | None, uuid.UUID | None, str], OrganizationPrimaryAssetLink] = {}
    for row in rows:
        if row.primary_asset_key in moves:
            moving.append(row)
        elif row.primary_asset_key in gone:
            drop.append(row)
        else:  # already under a new key, left there by an earlier rename or removal
            held[(row.primary_asset_key, row.record_id, row.group_id, row.source)] = row
    for row in moving:
        target = moves[row.primary_asset_key]
        other = held.get((target, row.record_id, row.group_id, row.source))
        if other is not None:
            kept = _kept_link(other, row)
            drop.append(row if kept is other else other)
            if kept is other:
                continue
        held[(target, row.record_id, row.group_id, row.source)] = row
        row.primary_asset_key = target
        _log(
            db,
            organization_id,
            "link",
            row.id,
            "update",
            origin="profile",
            actor=actor,
            before=before[row.id],
            after=_link_entry(row),
        )
    for row in drop:
        _log(
            db,
            organization_id,
            "link",
            row.id,
            "delete",
            origin="profile",
            actor=actor,
            before=before[row.id],
            after=None,
        )
        await db.delete(row)
    await db.flush()


async def primary_asset_link_counts(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, dict[str, int]]:
    """Per primary asset key, how many assets and groups support it, by source (#1978 S2).

    Counts the stored links (``manual``, ``opencrq``, ``rule``), a person's
    removal (``removed``) left out: what the Assets column of the primary
    assets table reads, so a synced link shows without touching the profile's
    ``asset_names``. One grouped query, whatever the number of links.
    """
    link = OrganizationPrimaryAssetLink
    rows = (
        await db.execute(
            select(link.primary_asset_key, link.source, func.count())
            .where(link.organization_id == organization_id, link.removed.is_(False))
            .group_by(link.primary_asset_key, link.source)
        )
    ).all()
    out: dict[str, dict[str, int]] = {}
    for primary_asset_key, source, count in rows:
        by_source = out.setdefault(str(primary_asset_key), {})
        by_source[str(source or "manual")] = by_source.get(str(source or "manual"), 0) + int(count)
    return out


async def primary_asset_link_coverage(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, dict[str, Any]]:
    """Per primary asset key, the records and groups linked to it and the links by source (#3880).

    What an agent reads beside each ``primary_assets`` row: the links rules and
    OpenCRQ wrote count with a person's, a removal (``removed``) left out.
    ``{key: {"records": n, "groups": n, "by_source": {source: n}}}``, one grouped
    query; a primary asset with no link is absent (the reader writes it as 0).
    """
    link = OrganizationPrimaryAssetLink
    rows = (
        await db.execute(
            select(link.primary_asset_key, link.source, func.count(link.record_id), func.count(link.group_id))
            .where(link.organization_id == organization_id, link.removed.is_(False))
            .group_by(link.primary_asset_key, link.source)
        )
    ).all()
    out: dict[str, dict[str, Any]] = {}
    for primary_asset_key, source, records_count, groups_count in rows:
        entry = out.setdefault(str(primary_asset_key), {"records": 0, "groups": 0, "by_source": {}})
        entry["records"] += int(records_count)
        entry["groups"] += int(groups_count)
        name = str(source or "manual")
        entry["by_source"][name] = entry["by_source"].get(name, 0) + int(records_count) + int(groups_count)
    return out


# ── Writes ────────────────────────────────────────────────────────────


def _is_hand(origin: str) -> bool:
    """A person's write (the form, the API): a sync, an import or an agent writing its source's rows owns them."""
    return not origin.startswith(("sync:", "agent:")) and origin not in ("import", "profile", "retention")


#: The origin of an agent's change an administrator asked for (#7561): a hand write, unlike the rows of a source an
#: agent loads (``agent:<source>``).
AGENT_ORIGIN = "agent"


def written_by_source(origin: str) -> bool:
    """Whether a sync, an import or a profile save wrote the change, rather than a person or an agent (#7561)."""
    return not _is_hand(origin) and not origin.startswith("agent:")


def agent_actor(agent_name: str, person_id: object) -> str:
    """The author the change log keeps of an agent's write: the agent, and the user id it acted for (#7561)."""
    suffix = f" for {person_id}"
    return f"agent:{(agent_name or 'unknown')[: 120 - len('agent:') - len(suffix)]}{suffix}"


async def agent_tags(
    db: AsyncSession, organization_id: uuid.UUID, rows: Mapping[uuid.UUID, Mapping[str, Any]]
) -> dict[uuid.UUID, frozenset[str]]:
    """The tags of the synced records *rows* (by record id) an agent wrote as the source's, read in the log (#7561).

    The row alone cannot tell them from the source's. A tag is the agent's when the newest change that added it came
    from an agent; one the log does not explain is left as the source's.
    """
    from app.services.organization.profile import SET_BY_PERSON

    left: dict[uuid.UUID, set[str]] = {}
    for record_id, row in rows.items():
        held = {str(t).casefold() for t in (row.get(SET_BY_PERSON) or {}).get("tags") or []}
        tags = {str(t).casefold() for t in row.get("tags") or []} - held
        if tags and _is_synced_row(row.get("source"), row.get("external_id")):
            left[record_id] = tags
    found: dict[uuid.UUID, set[str]] = {}
    ids = list(left)
    change = OrganizationAssetChange
    for start in range(0, len(ids), IN_CHUNK):
        log = await db.execute(
            select(change.entity_id, change.origin, change.before["tags"], change.after["tags"])
            .where(
                change.organization_id == organization_id,
                change.entity == "record",
                change.entity_id.in_(ids[start : start + IN_CHUNK]),
                change.after.has_key("tags"),
            )
            .order_by(change.id.desc())
        )
        for record_id, origin, before, after in log.all():
            added = {str(t).casefold() for t in after or []} - {str(t).casefold() for t in before or []}
            explained = left[record_id] & added
            left[record_id] -= explained
            if origin.startswith("agent:") and explained:
                found.setdefault(record_id, set()).update(explained)
    return {record_id: frozenset(tags) for record_id, tags in found.items()}


def _is_synced_row(source: str | None, external_id: str | None) -> bool:
    """Whether a record or group is owned by a platform sync (it comes back on the next sync if a person deletes it)."""
    from app.services.organization.profile import is_platform_source

    return is_platform_source(source or "") and bool((external_id or "").strip())


def _hand_delete(origin: str) -> bool:
    """A person deleting rows (the form, the API); a restore replays the log and keeps its own rule."""
    return _is_hand(origin) and origin != "restore"


def _synced_change(record: OrganizationAssetRecord, after: Mapping[str, Any]) -> list[str]:
    """The fields a hand write changes on a synced record that the #1367 lock keeps (empty: allowed)."""
    from app.services.inventory.platform_import import person_fields
    from app.services.organization.profile import (
        CRITICALITY_DERIVED,
        SERVER_FROM_OS,
        SET_BY_PERSON,
        SUBCATEGORY_GUESSED,
    )

    if not _is_synced_row(record.source, record.external_id):
        return []
    before = record_row(record)
    # The last four say how a value was found, never taken from the caller.
    how_found = (CRITICALITY_DERIVED, SET_BY_PERSON, SUBCATEGORY_GUESSED, SERVER_FROM_OS)
    free = {*person_fields("assets"), *_PROVENANCE, *how_found}
    # A field a later release added is absent of an older record: its empty default changes nothing (#6627).
    return sorted(
        k
        for k in set(before) | set(after)
        if k not in free and before.get(k) != after.get(k) and not (k not in before and not after.get(k))
    )


def _changed_row(
    before: Mapping[str, Any],
    changes: Mapping[str, Any],
    origin: str,
    precedence: Mapping[str, Sequence[str]] | None = None,
    agent_tags: Collection[str] = (),
) -> dict[str, Any]:
    """*before* with *changes* (``source`` and ``external_id`` never move).

    What a person types on a synced row is kept beside what its source sends (#7355); a restore puts the row back.
    *agent_tags*: those of :func:`agent_tags`, which a write that names the tags takes over or removes (#7561).
    """
    from app.services.organization.profile import SERVER_FROM_OS, SUBCATEGORY_GUESSED

    row = {**before, **{k: v for k, v in changes.items() if k not in ("source", "external_id", "id")}}
    if row.get("subcategory") != before.get("subcategory"):
        for name in (SUBCATEGORY_GUESSED, SERVER_FROM_OS):
            if name not in changes:
                row.pop(name, None)  # a type somebody writes is no guess (#7380)
    if not _is_hand(origin):
        return person_values.keep(before, row, precedence)
    if origin == "restore":
        return row
    for name in ("criticality", "tags"):
        if name in changes:  # read as the row holds them: "High" or a tag typed twice is no other value
            row[name] = validate_asset({**before, name: changes[name]})[name]
    return person_values.typed(
        before,
        row,
        precedence,
        level_named="criticality" in changes,
        agent_tags=agent_tags if "tags" in changes else (),
    )


def person_row(
    before: Mapping[str, Any],
    changes: Mapping[str, Any],
    precedence: Mapping[str, Sequence[str]] | None = None,
    agent_tags: Collection[str] = (),
) -> dict[str, Any]:
    """The row *changes* of a person, or of an agent for one, leave on the synced row *before* (#7561, pure)."""
    return validate_asset(_changed_row(before, changes, AGENT_ORIGIN, precedence, agent_tags))


async def person_precedence(
    db: AsyncSession, organization_id: uuid.UUID, rows: Iterable[Mapping[str, Any]]
) -> dict[str, tuple[str, ...]] | None:
    """The organization's order of sources, read only when one of *rows* holds a person's value (#7355)."""
    from app.services.organization.profile import SET_BY_PERSON

    if not any(row.get(SET_BY_PERSON) for row in rows):
        return None
    return (await _settings(db, organization_id))[1]


async def source_precedence(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, tuple[str, ...]]:
    """The organization's order of sources, field by field."""
    return (await _settings(db, organization_id))[1]


#: The fields that decide the level the scope gate reads: a person changing one makes the held signals due (#7355).
_LEVEL_FIELDS = ("criticality", "group", "tags")


def _mark_signals_due(
    record: OrganizationAssetRecord, before: Mapping[str, Any], after: Mapping[str, Any], origin: str
) -> None:
    """The signals held on *record* are due a new decision when a person changed what its level is read from."""
    if _is_hand(origin) and any((before.get(f) or None) != (after.get(f) or None) for f in _LEVEL_FIELDS):
        record.signals_due_at = _now()


async def _check_group(db: AsyncSession, organization_id: uuid.UUID, value: Mapping[str, Any]) -> None:
    name = str(value.get("group") or "").strip()
    if not name:
        return
    exists = (
        await db.execute(
            select(OrganizationAssetGroup.id).where(
                OrganizationAssetGroup.organization_id == organization_id,
                OrganizationAssetGroup.name_key == _key(name)[:200],
            )
        )
    ).scalar()
    if exists is None:
        raise RecordError(f"group: no asset group is named '{name}'")


async def get_record(db: AsyncSession, organization_id: uuid.UUID, record_id: uuid.UUID) -> OrganizationAssetRecord:
    record = (
        await db.execute(
            select(OrganizationAssetRecord).where(
                OrganizationAssetRecord.organization_id == organization_id, OrganizationAssetRecord.id == record_id
            )
        )
    ).scalar_one_or_none()
    if record is None:
        raise RecordNotFoundError("no asset record with this id")
    return record


async def create_record(
    db: AsyncSession, organization_id: uuid.UUID, row: Mapping[str, Any], *, origin: str, actor: str
) -> OrganizationAssetRecord:
    """Create one record (a person's row gets a generated ``external_id``); refresh its cluster."""
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    value = validate_asset(row)
    if not value["external_id"]:
        value["external_id"] = str(uuid.uuid4())
    if _is_hand(origin):
        value.pop("set_by_person", None)  # written by a change of a synced row, never by a caller (#7355)
        await _check_group(db, organization_id, value)
    taken = (
        await db.execute(
            select(OrganizationAssetRecord.id).where(
                OrganizationAssetRecord.organization_id == organization_id,
                OrganizationAssetRecord.source == value["source"],
                OrganizationAssetRecord.external_id == value["external_id"],
            )
        )
    ).scalar()
    if taken is not None:
        raise RecordError(f"an asset record from {value['source']} with external_id '{value['external_id']}' exists")
    (record,) = await _insert_records(db, organization_id, [value], actor=actor)
    _log(
        db,
        organization_id,
        "record",
        record.id,
        "create",
        origin=origin,
        actor=actor,
        before=None,
        after=record_row(record),
    )
    await refresh_clusters(db, organization_id, [record.id])
    return record


async def update_record(
    db: AsyncSession,
    organization_id: uuid.UUID,
    record_id: uuid.UUID,
    changes: Mapping[str, Any],
    *,
    origin: str,
    actor: str,
    if_match: int | None = None,
) -> OrganizationAssetRecord:
    """Change the fields *changes* names on one record (``source`` and ``external_id`` never move)."""
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    record = await get_record(db, organization_id, record_id)
    if if_match is not None and if_match != record.row_version:
        raise StaleRowError(f"the asset record changed since version {if_match} (now {record.row_version})")
    before = record_row(record)
    precedence = (
        (await _settings(db, organization_id))[1] if _is_synced_row(record.source, record.external_id) else None
    )
    by_agent = await agent_tags(db, organization_id, {record.id: before}) if "tags" in changes else {}
    value = validate_asset(_changed_row(before, changes, origin, precedence, by_agent.get(record.id, ())))
    if _is_hand(origin):
        locked = _synced_change(record, value)
        if locked:
            raise RecordError(
                f"'{record.name}' is kept in sync from {record.source}; {', '.join(locked)} cannot be changed by hand"
            )
        await _check_group(db, organization_id, value)
    if value == before:
        return record
    _apply(record, value, actor)
    _mark_signals_due(record, before, value, origin)
    await db.flush()
    await _write_identifiers(db, organization_id, [record])
    await _write_memberships(db, organization_id, [record])
    old, new = _diff(before, value)
    _log(db, organization_id, "record", record.id, "update", origin=origin, actor=actor, before=old, after=new)
    await refresh_clusters(db, organization_id, [record.id])
    return record


async def update_records(
    db: AsyncSession,
    organization_id: uuid.UUID,
    record_ids: Sequence[uuid.UUID],
    changes: Mapping[str, Any],
    *,
    origin: str,
    actor: str,
) -> tuple[list[OrganizationAssetRecord], list[dict[str, str]]]:
    """Set the same *changes* on several records in one write (#4129): one lock, one cluster refresh.

    The bulk form of :func:`update_record`: a record that refuses the change (a field its sync sends, an unknown
    group, a bad value) is reported with its reason and the others are written. An id of another organization is
    reported as not found. Answers the records written (changed or already holding the value) and the refusals.
    """
    if len(record_ids) > MAX_BATCH:
        raise RecordError(f"at most {MAX_BATCH} records per call")
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    wanted = list(dict.fromkeys(record_ids))
    found: dict[uuid.UUID, OrganizationAssetRecord] = {}
    for start in range(0, len(wanted), IN_CHUNK):
        chunk = wanted[start : start + IN_CHUNK]
        rows = await db.execute(
            select(OrganizationAssetRecord).where(
                OrganizationAssetRecord.organization_id == organization_id,
                OrganizationAssetRecord.id.in_(chunk),
            )
        )
        found.update({r.id: r for r in rows.scalars().all()})
    written: list[OrganizationAssetRecord] = []
    changed: list[OrganizationAssetRecord] = []
    refused: list[dict[str, str]] = []
    diffs: list[tuple[uuid.UUID, dict[str, Any], dict[str, Any]]] = []
    synced = any(_is_synced_row(r.source, r.external_id) for r in found.values())
    precedence = (await _settings(db, organization_id))[1] if synced else None
    by_agent = (
        await agent_tags(db, organization_id, {r.id: record_row(r) for r in found.values()})
        if synced and "tags" in changes
        else {}
    )
    for record_id in wanted:
        record = found.get(record_id)
        if record is None:
            refused.append({"id": str(record_id), "reason": "asset record not found"})
            continue
        before = record_row(record)
        try:
            value = validate_asset(_changed_row(before, changes, origin, precedence, by_agent.get(record_id, ())))
            if _is_hand(origin):
                locked = _synced_change(record, value)
                if locked:
                    raise RecordError(
                        f"'{record.name}' is kept in sync from {record.source}; {', '.join(locked)} cannot be changed by hand"
                    )
                await _check_group(db, organization_id, value)
        except RecordError as exc:
            refused.append({"id": str(record_id), "reason": str(exc)})
            continue
        written.append(record)
        if value == before:
            continue
        _apply(record, value, actor)
        _mark_signals_due(record, before, value, origin)
        changed.append(record)
        old, new = _diff(before, value)
        diffs.append((record.id, old, new))
    if changed:
        await db.flush()
        await _write_identifiers(db, organization_id, changed)
        await _write_memberships(db, organization_id, changed)
        for record_id, old, new in diffs:
            _log(db, organization_id, "record", record_id, "update", origin=origin, actor=actor, before=old, after=new)
        await refresh_clusters(db, organization_id, [r.id for r in changed])
    return written, refused


def _apply(record: OrganizationAssetRecord, value: Mapping[str, Any], actor: str) -> None:
    for column, item in _columns(value).items():
        setattr(record, column, item)
    record.row_version = int(record.row_version or 0) + 1
    record.updated_by = actor[:120]
    record.updated_at = _now()


async def delete_records(
    db: AsyncSession,
    organization_id: uuid.UUID,
    record_ids: Sequence[uuid.UUID],
    *,
    origin: str,
    actor: str,
    if_match: int | None = None,
) -> list[uuid.UUID]:
    """Delete records of this organization (an unknown id is skipped); log each; refresh their clusters.

    A person's delete (#1729) never removes a record a platform sync owns: one such record asked alone is refused
    (422), and in a batch it is skipped (the answer names only the removed ids).
    """
    if len(record_ids) > MAX_BATCH:
        raise RecordError(f"at most {MAX_BATCH} records per call")
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    records = list(
        (
            await db.execute(
                select(OrganizationAssetRecord).where(
                    OrganizationAssetRecord.organization_id == organization_id,
                    OrganizationAssetRecord.id.in_(list(record_ids)),
                )
            )
        )
        .scalars()
        .all()
    )
    if if_match is not None and len(records) == 1 and records[0].row_version != if_match:
        raise StaleRowError(f"the asset record changed since version {if_match} (now {records[0].row_version})")
    if _hand_delete(origin):
        kept = [r for r in records if not _is_synced_row(r.source, r.external_id)]
        if len(record_ids) == 1 and records and not kept:
            raise RecordError(
                "this asset record is kept in sync by its source; it goes when its source no longer reports it"
            )
        records = kept
    return await _remove(db, organization_id, records, origin=origin, actor=actor)


async def _remove(
    db: AsyncSession, organization_id: uuid.UUID, records: Sequence[OrganizationAssetRecord], *, origin: str, actor: str
) -> list[uuid.UUID]:
    if not records:
        return []
    ids = [r.id for r in records]
    # The closure is read before the rows go: their assets and key neighbours are re-matched without them.
    closure = await identity_closure(db, organization_id, ids)
    for record in records:
        _log(
            db,
            organization_id,
            "record",
            record.id,
            "delete",
            origin=origin,
            actor=actor,
            before=record_row(record),
            after=None,
        )
    await db.execute(delete(OrganizationAssetRecord).where(OrganizationAssetRecord.id.in_(ids)))
    await db.flush()
    if not closure.assets and len(closure) > MAX_CLOSURE:
        # An oversized closure carries no assets: rebuild the organization, so the
        # canonical assets and sources of the deleted records do not stay behind.
        await rebuild_from_records(db, organization_id, locked=True)
        return ids
    removed = set(ids)
    await refresh_clusters(
        db, organization_id, [], closure=[i for i in closure if i not in removed], gone=closure.assets
    )
    return ids


async def upsert_records(
    db: AsyncSession,
    organization_id: uuid.UUID,
    rows: Sequence[Mapping[str, Any]],
    *,
    origin: str,
    actor: str,
    keep_software: frozenset[tuple[str, str]] = frozenset(),
) -> WriteResult:
    """Create or update records by ``(source, external_id)`` in one pass (a sync, an import, an agent, the API).

    *keep_software*: the refs of rows that cannot carry inline software (a
    profile model row); their record keeps the software it holds.

    A row without ``external_id`` from a person gets a new one (a create). A row
    equal to the stored record is left as it was and not logged. Hand origins keep
    the #1367 lock and the group check; a sync owns its rows.
    """
    if len(rows) > MAX_BATCH:
        raise RecordError(f"at most {MAX_BATCH} rows per call")
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    values: list[dict[str, Any]] = []
    tags_sent: set[tuple[str, str]] = set()
    for position, raw in enumerate(rows):
        try:
            value = validate_asset(raw)
        except RecordError as exc:
            raise RecordError(f"rows[{position}].{exc}") from None
        if not value["external_id"]:
            value["external_id"] = str(uuid.uuid4())
        if "tags" in raw:
            tags_sent.add((value["source"], value["external_id"]))
        values.append(value)
    refs = list({(v["source"], v["external_id"]) for v in values})
    stored: dict[tuple[str, str], OrganizationAssetRecord] = {}
    for start in range(0, len(refs), 1000):
        chunk = refs[start : start + 1000]
        for record in (
            await db.execute(
                select(OrganizationAssetRecord).where(
                    OrganizationAssetRecord.organization_id == organization_id,
                    tuple_(OrganizationAssetRecord.source, OrganizationAssetRecord.external_id).in_(chunk),
                )
            )
        ).scalars():
            stored[(record.source, record.external_id)] = record
    result = WriteResult()
    fresh: list[dict[str, Any]] = []
    changed: list[OrganizationAssetRecord] = []
    typed = _is_hand(origin) and origin != "restore"
    if typed and any(_is_synced_row(*ref) for ref in stored):
        precedence: Mapping[str, Sequence[str]] | None = (await _settings(db, organization_id))[1]
    else:
        precedence = await person_precedence(db, organization_id, (r.fields or {} for r in stored.values()))
    by_agent = (
        await agent_tags(db, organization_id, {r.id: record_row(r) for ref, r in stored.items() if ref in tags_sent})
        if typed
        else {}
    )
    for value in values:
        ref = (value["source"], value["external_id"])
        found = stored.get(ref)
        if found is None:
            if typed:
                value.pop("set_by_person", None)
            if _is_hand(origin):
                await _check_group(db, organization_id, value)
            fresh.append(value)  # a duplicate row of the batch is dropped below, the first kept
            continue
        record = found
        if ref in keep_software and "software" not in value and (record.fields or {}).get("software"):
            # A profile model row carries no inline software: the save keeps the record's own list.
            value["software"] = record.fields["software"]
        before = record_row(record)
        loose = by_agent.get(record.id, ())
        if typed and (loose or before != value):
            value = validate_asset(person_values.typed(before, value, precedence, agent_tags=loose))
        elif not _is_hand(origin):
            value = validate_asset(person_values.keep(before, value, precedence))
        if before == value:
            result.unchanged += 1
            continue
        if _is_hand(origin):
            locked = _synced_change(record, value)
            if locked:
                raise RecordError(
                    f"'{record.name}' is kept in sync from {record.source}; {', '.join(locked)} cannot be changed by hand"
                )
            await _check_group(db, organization_id, value)
        _apply(record, value, actor)
        _mark_signals_due(record, before, value, origin)
        old, new = _diff(before, value)
        _log(db, organization_id, "record", record.id, "update", origin=origin, actor=actor, before=old, after=new)
        changed.append(record)
        result.updated.append(record.id)
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for v in fresh:
        ref = (v["source"], v["external_id"])
        if ref not in seen:
            seen.add(ref)
            unique.append(v)
    # #7459: an asset removed because nobody saw it stays out until its source gives a newer date.
    fresh, back, result.still_unseen = await asset_retention.returning(
        db, organization_id, unique, restoring=origin == "restore"
    )
    await db.flush()
    if changed:
        await _write_identifiers(db, organization_id, changed)
        await _write_memberships(db, organization_id, changed)
    inserted = await _insert_records(
        db, organization_id, [validate_asset(v) if back else v for v in fresh], actor=actor
    )
    await asset_retention.give_back(db, organization_id, inserted, back)
    for record in inserted:
        _log(
            db,
            organization_id,
            "record",
            record.id,
            "create",
            origin=origin,
            actor=actor,
            before=None,
            after=record_row(record),
        )
        result.created.append(record.id)
    await db.flush()
    touched = [*result.created, *result.updated]
    if touched:
        await refresh_clusters(db, organization_id, touched)
        await asset_retention.give_back_owners(db, organization_id, inserted, back)
        await _suggest_owners(db, organization_id, touched)
    return result


async def _suggest_owners(db: AsyncSession, organization_id: uuid.UUID, record_ids: Sequence[uuid.UUID]) -> None:
    """A synced record's asset owner suggests its asset's CTEM owner (#5150), never a person's or a device user.

    A suite platform XTM One pushes assets to (OpenCRQ, OpenAEV) answers back what it was sent: its text is
    no suggestion when another record of the same asset already holds it, as asset owner or device user
    (#5583, the echo of a pushed name); :func:`asset_owners.suggest_owners` also drops a text that
    resolves to nobody from those platforms.
    """
    from app.services.inventory import asset_owners as owners

    rows = (
        await db.execute(
            select(
                OrganizationAssetRecord.source,
                OrganizationAssetRecord.asset_owner,
                OrganizationAsset.canonical_key,
                OrganizationAssetRecord.asset_id,
            )
            .join(OrganizationAsset, OrganizationAsset.id == OrganizationAssetRecord.asset_id)
            .where(OrganizationAssetRecord.id.in_(list(record_ids)), OrganizationAssetRecord.asset_owner != "")
        )
    ).all()
    echo_assets = sorted({asset_id for source, _t, _k, asset_id in rows if source in owners.ECHO_SOURCES})
    held: dict[uuid.UUID, set[str]] = {}
    if echo_assets:
        for asset_id, source, fields in (
            await db.execute(
                select(
                    OrganizationAssetRecord.asset_id, OrganizationAssetRecord.source, OrganizationAssetRecord.fields
                ).where(OrganizationAssetRecord.asset_id.in_(echo_assets))
            )
        ).all():
            if source in owners.ECHO_SOURCES:
                continue
            for name in ("asset_owner", "device_user", "owner"):
                text_value = owners.text_key((fields or {}).get(name))
                if text_value:
                    held.setdefault(asset_id, set()).add(text_value)
    batch = [
        (str(key), str(owner_text), str(source))
        for source, owner_text, key, asset_id in rows
        if source not in owners.HAND_SOURCES
        and source not in owners.DEVICE_USER_SOURCES
        and not (source in owners.ECHO_SOURCES and owners.text_key(owner_text) in held.get(asset_id, set()))
    ]
    if batch:
        await owners.suggest_owners(db, organization_id, "asset", batch)


async def remove_gone(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    source: str,
    sync_id: str,
    seen_external_ids: Iterable[str],
    actor: str,
) -> list[uuid.UUID]:
    """Delete the records of *sync_id* (from *source*) whose ``external_id`` the sync no longer saw.

    The seen ids go to a temporary table and the set difference is one SQL
    statement, so a sync of a million rows never loads them.
    """
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    await db.execute(
        text("CREATE TEMP TABLE IF NOT EXISTS _asset_seen (external_id varchar(200) PRIMARY KEY) ON COMMIT DROP")
    )
    await db.execute(text("TRUNCATE _asset_seen"))
    batch = [{"e": str(e)[:200]} for e in dict.fromkeys(seen_external_ids) if e]
    for start in range(0, len(batch), 5000):
        await db.execute(
            text("INSERT INTO _asset_seen (external_id) VALUES (:e) ON CONFLICT DO NOTHING"),
            batch[start : start + 5000],
        )
    gone_ids = [
        row[0]
        for row in (
            await db.execute(
                text(
                    "SELECT r.id FROM organization_asset_records r WHERE r.organization_id = :org AND r.source = :src "
                    "AND r.sync_id = :sync AND NOT EXISTS (SELECT 1 FROM _asset_seen s WHERE s.external_id = r.external_id)"
                ),
                {"org": organization_id, "src": source, "sync": sync_id},
            )
        ).all()
    ]
    records = (
        list(
            (
                await db.execute(select(OrganizationAssetRecord).where(OrganizationAssetRecord.id.in_(gone_ids)))
            ).scalars()
        )
        if gone_ids
        else []
    )
    return await _remove(db, organization_id, records, origin=f"sync:{sync_id}", actor=actor)


# ── Groups ────────────────────────────────────────────────────────────


async def get_group(db: AsyncSession, organization_id: uuid.UUID, group_id: uuid.UUID) -> OrganizationAssetGroup:
    group = (
        await db.execute(
            select(OrganizationAssetGroup).where(
                OrganizationAssetGroup.organization_id == organization_id, OrganizationAssetGroup.id == group_id
            )
        )
    ).scalar_one_or_none()
    if group is None:
        raise RecordNotFoundError("no asset group with this id")
    return group


async def upsert_group(
    db: AsyncSession,
    organization_id: uuid.UUID,
    row: Mapping[str, Any],
    *,
    origin: str,
    actor: str,
    group_id: uuid.UUID | None = None,
    if_match: int | None = None,
) -> OrganizationAssetGroup:
    """Create a group, or change the one *group_id* names; records naming it join it."""
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    group = await get_group(db, organization_id, group_id) if group_id is not None else None
    if group is not None and if_match is not None and if_match != group.row_version:
        raise StaleRowError(f"the asset group changed since version {if_match} (now {group.row_version})")
    before = group_row(group) if group is not None else None
    value = validate_group({**(before or {}), **{k: v for k, v in row.items() if k != "id"}})
    if group is not None:
        value["source"], value["external_id"] = group.source, group.external_id
    elif not value["external_id"]:
        value["external_id"] = str(uuid.uuid4())
    name_key = _key(value["name"])[:200]
    clash = (
        await db.execute(
            select(OrganizationAssetGroup.id).where(
                OrganizationAssetGroup.organization_id == organization_id,
                OrganizationAssetGroup.name_key == name_key,
                OrganizationAssetGroup.id != (group.id if group is not None else uuid.UUID(int=0)),
            )
        )
    ).scalar()
    if clash is not None:
        raise RecordError(f"an asset group is already named '{value['name']}'")
    fields = {k: v for k, v in value.items() if k not in _PROVENANCE}
    if group is None:
        group = OrganizationAssetGroup(
            organization_id=organization_id,
            source=value["source"],
            external_id=value["external_id"],
            sync_id=value["sync_id"],
            name=value["name"],
            name_key=name_key,
            fields=fields,
            created_by=actor[:120],
            updated_by=actor[:120],
        )
        db.add(group)
        await db.flush()
        _log(db, organization_id, "group", group.id, "create", origin=origin, actor=actor, before=None, after=value)
    elif value != before:
        group.name, group.name_key, group.fields, group.sync_id = value["name"], name_key, fields, value["sync_id"]
        group.row_version = int(group.row_version or 0) + 1
        group.updated_by, group.updated_at = actor[:120], _now()
        old, new = _diff(before or {}, value)
        _log(db, organization_id, "group", group.id, "update", origin=origin, actor=actor, before=old, after=new)
        await db.flush()
    members = list(
        (
            await db.execute(
                select(OrganizationAssetRecord).where(
                    OrganizationAssetRecord.organization_id == organization_id,
                    OrganizationAssetRecord.group_key == name_key,
                )
            )
        ).scalars()
    )
    await _write_memberships(db, organization_id, members)
    return group


async def delete_group(
    db: AsyncSession,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    origin: str,
    actor: str,
    if_match: int | None = None,
) -> None:
    """Delete a group; its records keep their rows and lose the group (each logged)."""
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    group = await get_group(db, organization_id, group_id)
    if if_match is not None and if_match != group.row_version:
        raise StaleRowError(f"the asset group changed since version {if_match} (now {group.row_version})")
    if _hand_delete(origin) and _is_synced_row(group.source, group.external_id):
        # A person's delete (#1729) never removes a group a platform sync owns: it would come back on the next sync.
        raise RecordError(
            "this asset group is kept in sync by its source; it goes when its source no longer reports it"
        )
    members = list(
        (
            await db.execute(
                select(OrganizationAssetRecord).where(
                    OrganizationAssetRecord.organization_id == organization_id,
                    OrganizationAssetRecord.group_key == group.name_key,
                )
            )
        ).scalars()
    )
    for record in members:
        before = record_row(record)
        _apply(record, {**before, "group": ""}, actor)
        _log(
            db,
            organization_id,
            "record",
            record.id,
            "update",
            origin=origin,
            actor=actor,
            before={"group": before.get("group")},
            after={"group": ""},
        )
    _log(
        db,
        organization_id,
        "group",
        group.id,
        "delete",
        origin=origin,
        actor=actor,
        before=group_row(group),
        after=None,
    )
    await db.delete(group)
    await db.flush()
    # The group's owner (set or suggested) leaves with it (#5393).
    from app.services.inventory import asset_owners as owners

    await owners.drop_gone_subjects(db, organization_id, asset_keys=[], group_keys=[str(group_id)])
    if members:
        await refresh_clusters(db, organization_id, [r.id for r in members])


# ── Identity: the closure and the incremental refresh ────────────────


class Closure(list[uuid.UUID]):
    """Record ids, with the canonical assets they were in before the write (``assets``)."""

    assets: set[uuid.UUID]

    def __init__(self, ids: Iterable[uuid.UUID] = (), assets: Iterable[uuid.UUID] = ()) -> None:
        super().__init__(ids)
        self.assets = set(assets)


async def _settings(db: AsyncSession, organization_id: uuid.UUID) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
    from app.services.domain_settings import stored_profile
    from app.services.organization.profile import current_version

    version = await current_version(db, organization_id)
    return store.identity_settings(await stored_profile(db, version))


async def identity_closure(db: AsyncSession, organization_id: uuid.UUID, record_ids: Iterable[uuid.UUID]) -> Closure:
    """The records whose canonical asset can change when *record_ids* change (see the module docstring).

    Past :data:`MAX_CLOSURE` records the closure stops growing and is answered
    with ``assets`` empty and every id: the caller rebuilds the organization.
    """
    key_order, _precedence = await _settings(db, organization_id)
    strong = tuple(key_order or identity.DEFAULT_KEY_ORDER)
    decisions = await store.load_decisions(db, organization_id)
    decision_groups = [set(g) for g in decisions.merges] + [set(p) for p in decisions.splits]
    ids: set[uuid.UUID] = set(record_ids)
    assets: set[uuid.UUID] = set()
    frontier = set(ids)
    while frontier:
        if len(ids) > MAX_CLOSURE:
            return Closure(ids, ())
        new: set[uuid.UUID] = set()
        # The current assets of the frontier and every record they hold.
        held = {
            a
            for (a,) in (
                await db.execute(
                    select(OrganizationAssetRecord.asset_id).where(
                        OrganizationAssetRecord.id.in_(frontier), OrganizationAssetRecord.asset_id.is_not(None)
                    )
                )
            ).all()
        } - assets
        if held:
            assets |= held
            new |= {
                r
                for (r,) in (
                    await db.execute(
                        select(OrganizationAssetRecord.id).where(OrganizationAssetRecord.asset_id.in_(held))
                    )
                ).all()
            }
        # Every record sharing a strong key with the frontier.
        mine = select(OrganizationAssetIdentifier.kind, OrganizationAssetIdentifier.value).where(
            OrganizationAssetIdentifier.record_id.in_(frontier),
            OrganizationAssetIdentifier.kind.in_((*strong, "device_id", identity.OWN_RECORD_ID)),
        )
        held_keys = [(kind, value) for kind, value in (await db.execute(mine)).all()]
        pair = ("device_id", identity.OWN_RECORD_ID)
        new |= await _own_id_linked(db, organization_id, frontier, {v for kind, v in held_keys if kind in pair})
        keys = [k for k in held_keys if k[0] not in pair]
        if keys:
            for start in range(0, len(keys), 1000):
                chunk = [tuple(k) for k in keys[start : start + 1000]]
                new |= {
                    r
                    for (r,) in (
                        await db.execute(
                            select(OrganizationAssetIdentifier.record_id).where(
                                OrganizationAssetIdentifier.organization_id == organization_id,
                                tuple_(OrganizationAssetIdentifier.kind, OrganizationAssetIdentifier.value).in_(chunk),
                            )
                        )
                    ).all()
                }
        new |= await _edr_linked(db, organization_id, frontier)
        # The records an administrator's merge or split names with the frontier.
        if decision_groups:
            refs = {
                identity.RecordRef(s, e)
                for s, e in (
                    await db.execute(
                        select(OrganizationAssetRecord.source, OrganizationAssetRecord.external_id).where(
                            OrganizationAssetRecord.id.in_(frontier)
                        )
                    )
                ).all()
            }
            named = {ref for group in decision_groups if group & refs for ref in group} - refs
            named_refs = [(ref.source, ref.external_id) for ref in named]
            for start in range(0, len(named_refs), IN_CHUNK):
                new |= {
                    r
                    for (r,) in (
                        await db.execute(
                            select(OrganizationAssetRecord.id).where(
                                OrganizationAssetRecord.organization_id == organization_id,
                                tuple_(OrganizationAssetRecord.source, OrganizationAssetRecord.external_id).in_(
                                    named_refs[start : start + IN_CHUNK]
                                ),
                            )
                        )
                    ).all()
                }
        frontier = new - ids
        ids |= frontier
    return Closure(sorted(ids), assets)


async def _own_id_linked(
    db: AsyncSession, organization_id: uuid.UUID, frontier: set[uuid.UUID], values: set[str]
) -> set[uuid.UUID]:
    """The records sharing one of *values*, the device ids of *frontier*, or a record's own id with it (#7442).

    A copy written before the record it copies is stored as a device id and the record's own id is not: each is looked
    up as the other, both ways, so the two are matched together whichever a sync writes first.
    """
    from app.services.inventory import asset_owners as owners

    rec = OrganizationAssetRecord
    found: set[uuid.UUID] = set()
    # A source writes its ids in one case; the key is kept lower-case.
    spelled = sorted({spelling for value in values for spelling in (value, value.upper())})
    for start in range(0, len(spelled), IN_CHUNK):
        found |= set(
            (
                await db.execute(
                    select(rec.id).where(
                        rec.organization_id == organization_id,
                        rec.external_id.in_(spelled[start : start + IN_CHUNK]),
                        rec.source.not_in(owners.HAND_SOURCES),
                    )
                )
            ).scalars()
        )
    listed = (
        await db.execute(select(rec.external_id).where(rec.id.in_(frontier), rec.source.not_in(owners.HAND_SOURCES)))
    ).scalars()
    asked = sorted(values | {key for e in listed if (key := identity.normalize_identifier("device_id", e))})
    ident = OrganizationAssetIdentifier
    for start in range(0, len(asked), IN_CHUNK):
        found |= set(
            (
                await db.execute(
                    select(ident.record_id).where(
                        ident.organization_id == organization_id,
                        ident.kind.in_(("device_id", identity.OWN_RECORD_ID)),
                        ident.value.in_(asked[start : start + IN_CHUNK]),
                    )
                )
            ).scalars()
        )
    return found


async def _settle_own_ids(
    db: AsyncSession, organization_id: uuid.UUID, records: Sequence[OrganizationAssetRecord]
) -> None:
    """Store the device ids of *records* that are only a record's own id under their own kind, and back (#7442).

    The keys of a record are written from the record alone; whether a value is another record's own id is known once
    they are matched together. Every reader of the ``device_id`` keys then reads real device ids only.
    """
    ident = OrganizationAssetIdentifier
    sources = [_source_record(r) for r in records]
    own = await asyncio.to_thread(identity.own_record_ids, sources)
    ordered = sorted(own)
    for start in range(0, len(ordered), IN_CHUNK):
        await db.execute(
            update(ident)
            .where(
                ident.organization_id == organization_id,
                ident.kind == "device_id",
                ident.value.in_(ordered[start : start + IN_CHUNK]),
            )
            .values(kind=identity.OWN_RECORD_ID)
            .execution_options(synchronize_session=False)
        )
    ids = {r.id for r in records}
    stored = await db.execute(
        select(ident.id, ident.record_id, ident.value).where(
            ident.organization_id == organization_id, ident.kind == identity.OWN_RECORD_ID
        )
    )
    # A copy whose record left the inventory names nothing the inventory knows: a device id like any other.
    back = [key_id for key_id, record_id, value in stored.all() if record_id in ids and value not in own]
    for start in range(0, len(back), IN_CHUNK):
        await db.execute(
            update(ident)
            .where(ident.id.in_(back[start : start + IN_CHUNK]))
            .values(kind="device_id")
            .execution_options(synchronize_session=False)
        )


async def _edr_linked(db: AsyncSession, organization_id: uuid.UUID, frontier: set[uuid.UUID]) -> set[uuid.UUID]:
    """The EDR records the OpenAEV assets of *frontier* reference, and the OpenAEV assets that reference its EDR
    records (#6627): a replacement chain brings them along, so they are matched together."""
    ident, rec = OrganizationAssetIdentifier, OrganizationAssetRecord
    found: set[uuid.UUID] = set()
    references = list(
        (
            await db.execute(
                select(ident.value).where(ident.record_id.in_(frontier), ident.kind == identity.EDR_REFERENCE)
            )
        ).scalars()
    )
    # An EDR writes its ids in one case; the reference is kept lower-case.
    spelled = sorted({spelling for value in references for spelling in (value, value.upper())})
    for start in range(0, len(spelled), IN_CHUNK):
        found |= set(
            (
                await db.execute(
                    select(rec.id).where(
                        rec.organization_id == organization_id,
                        rec.source.in_(identity.EDR_SOURCES),
                        rec.external_id.in_(spelled[start : start + IN_CHUNK]),
                    )
                )
            ).scalars()
        )
    listed = (
        await db.execute(select(rec.external_id).where(rec.id.in_(frontier), rec.source.in_(identity.EDR_SOURCES)))
    ).scalars()
    machine_ids = sorted({key for e in listed if (key := identity.normalize_identifier(identity.EDR_REFERENCE, e))})
    for start in range(0, len(machine_ids), IN_CHUNK):
        found |= set(
            (
                await db.execute(
                    select(ident.record_id).where(
                        ident.organization_id == organization_id,
                        ident.kind == identity.EDR_REFERENCE,
                        ident.value.in_(machine_ids[start : start + IN_CHUNK]),
                    )
                )
            ).scalars()
        )
    return found


async def refresh_clusters(
    db: AsyncSession,
    organization_id: uuid.UUID,
    record_ids: Sequence[uuid.UUID],
    *,
    closure: Sequence[uuid.UUID] | None = None,
    gone: Iterable[uuid.UUID] = (),
) -> int:
    """Re-match the identity closure of *record_ids* and rewrite its canonical assets; answer how many.

    *closure* passes a closure read before a delete (its records already gone);
    *gone* the assets those records were in.
    """
    if closure is None:
        found = await identity_closure(db, organization_id, record_ids)
        if record_ids and not found.assets and len(found) > MAX_CLOSURE:
            return await rebuild_from_records(db, organization_id, locked=True)
        closure, gone = list(found), found.assets
    records = (
        list(
            (
                await db.execute(select(OrganizationAssetRecord).where(OrganizationAssetRecord.id.in_(list(closure))))
            ).scalars()
        )
        if closure
        else []
    )
    was = {r.id: r.asset_id for r in records if r.asset_id}
    old_assets = set(gone) | set(was.values())
    known: dict[str, uuid.UUID] = {}
    if old_assets:
        known = _as_map(
            (
                await db.execute(
                    select(OrganizationAsset.canonical_key, OrganizationAsset.id).where(
                        OrganizationAsset.id.in_(old_assets)
                    )
                )
            ).all()
        )
    had_software = await _hold_software(db, old_assets)
    if old_assets:
        await db.execute(
            update(OrganizationAssetRecord)
            .where(OrganizationAssetRecord.asset_id.in_(old_assets))
            .values(asset_id=None)
        )
        await db.execute(delete(OrganizationAsset).where(OrganizationAsset.id.in_(old_assets)))
    written = await _write_things(db, organization_id, records, known)
    await _refresh_possible_matches(db, organization_id, written)
    if had_software or await _hold_software(db, written):
        await _sync_software(db, organization_id)
    else:
        # No installation left or came (#6822): the software entity stands. What is cached from the
        # inventory and the software store together is dropped all the same.
        from app.services.inventory import software_store

        software_store.invalidate_for_write(db, organization_id)
    await _follow_moves(db, organization_id, records, was, known)
    await _drop_gone_owners(db, organization_id, known)
    return len(written)


async def _follow_moves(
    db: AsyncSession,
    organization_id: uuid.UUID,
    records: Sequence[OrganizationAssetRecord],
    was: Mapping[uuid.UUID, uuid.UUID],
    known: Mapping[str, uuid.UUID],
) -> int:
    """What hangs on an asset's id or key follows its records when a re-match joins or parts assets (#6627);
    answers how many assets were parted.

    *was* is each record's asset before the write, *known* the canonical keys of those assets. An asset that is
    gone hands its owner and its findings to the asset its first record is in now; the findings of an asset whose
    records are now in several are linked again. Links to primary assets, administrator decisions and SBOMs are
    kept on the records and need nothing.
    """
    now: dict[uuid.UUID, dict[uuid.UUID, OrganizationAssetRecord]] = {}
    for record in records:
        old = was.get(record.id)
        if old is not None and record.asset_id is not None:
            now.setdefault(old, {}).setdefault(record.asset_id, record)
    kept = {r.asset_id for r in records}
    parted = {old for old, held in now.items() if len(held) > 1}
    lost = {old for old in now if old not in kept}
    if not parted and not lost:
        return 0
    from app.services import exposure_finding_assets as finding_links
    from app.services.inventory import asset_owners as owners

    key_of = {asset_id: key for key, asset_id in known.items()}
    moved: dict[uuid.UUID, uuid.UUID] = {}
    for record in records:
        old = was.get(record.id)
        if old in lost and record.asset_id is not None:
            own = identity.canonical_id([identity.RecordRef(record.source, record.external_id)])
            if old not in moved or own == key_of.get(old):
                moved[old] = record.asset_id
    keys: dict[uuid.UUID, str] = {}
    targets = sorted(set(moved.values()))
    for start in range(0, len(targets), IN_CHUNK):
        keys |= _as_map(
            (
                await db.execute(
                    select(OrganizationAsset.id, OrganizationAsset.canonical_key).where(
                        OrganizationAsset.id.in_(targets[start : start + IN_CHUNK])
                    )
                )
            ).all()
        )
    await owners.follow_assets(
        db, organization_id, {key_of[old]: keys[new] for old, new in moved.items() if old in key_of and new in keys}
    )
    await finding_links.follow_assets(db, organization_id, moved=moved, parted=parted)
    ids = [r.id for r in records if was.get(r.id) in lost]
    for start in range(0, len(ids), IN_CHUNK):
        await _suggest_owners(db, organization_id, ids[start : start + IN_CHUNK])
    return len(parted)


async def _drop_gone_owners(db: AsyncSession, organization_id: uuid.UUID, known: Mapping[str, uuid.UUID]) -> None:
    """The owner suggestions of the canonical keys a re-match no longer writes leave with their asset (#5393)."""
    if not known:
        return
    from app.services.inventory import asset_owners as owners

    await owners.drop_gone_subjects(db, organization_id, asset_keys=list(known), group_keys=[])


async def _write_things(
    db: AsyncSession,
    organization_id: uuid.UUID,
    records: Sequence[OrganizationAssetRecord],
    known: Mapping[str, uuid.UUID],
) -> set[uuid.UUID]:
    if not records:
        return set()
    key_order, precedence = await _settings(db, organization_id)
    await _settle_own_ids(db, organization_id, records)
    sources = [_source_record(r) for r in records]
    refs = {s.ref for s in sources}
    sboms = {ref: docs for ref, docs in (await store.load_sboms(db, organization_id)).items() if ref in refs}
    decisions = await store.load_decisions(db, organization_id)
    rows = [record_row(r) for r in records]
    # Pure and CPU-bound over the whole organization on a rebuild (#4152): off the event loop, so a
    # rebuild never stalls the web worker's requests and health probes.
    things = await asyncio.to_thread(
        functools.partial(
            store.canonical_rows, rows, key_order=key_order, precedence=precedence, decisions=decisions, sboms=sboms
        )
    )
    for thing in things:
        # Weak-key hints are recomputed against the whole organization below; a strong-key match a more
        # reliable key refused (#4229) stays: both of its assets are in this closure, rewritten together.
        thing["possible_matches"] = [h for h in thing["possible_matches"] if h.get("kind") not in identity.WEAK_KINDS]
    held = await store.write_canonical(
        db, organization_id, things, known, profile_version=await imported_version(db, organization_id)
    )
    by_ref = {s.ref: r for s, r in zip(sources, records, strict=True)}
    pointed: list[dict[str, Any]] = []
    for ref, asset_id in held.items():
        record = by_ref.get(ref)
        if record is not None:
            pointed.append({"id": record.id, "asset_id": asset_id})
            # Kept in step without being dirtied (#4191): the next flush's listeners never walk
            # every record of the organization again.
            set_committed_value(record, "asset_id", asset_id)
    for start in range(0, len(pointed), store.WRITE_CHUNK):
        await db.execute(update(OrganizationAssetRecord), pointed[start : start + store.WRITE_CHUNK])
    return set(held.values())


async def _refresh_possible_matches(db: AsyncSession, organization_id: uuid.UUID, assets: set[uuid.UUID]) -> None:
    """The weak-key hints of *assets* and of every asset sharing a weak key with them, read from the identifiers."""
    if not assets:
        return
    key_order, _p = await _settings(db, organization_id)
    weak = sorted(k for k in identity.WEAK_KINDS if k not in key_order)
    if not weak:
        return
    ident, rec = OrganizationAssetIdentifier, OrganizationAssetRecord
    values = (
        await db.execute(
            select(ident.kind, ident.value)
            .join(rec, rec.id == ident.record_id)
            .where(rec.asset_id.in_(assets), ident.kind.in_(weak))
            .distinct()
        )
    ).all()
    if not values:
        return
    pairs = (
        await db.execute(
            select(ident.kind, ident.value, rec.asset_id)
            .join(rec, rec.id == ident.record_id)
            .where(
                ident.organization_id == organization_id,
                tuple_(ident.kind, ident.value).in_([tuple(v) for v in values]),
                rec.asset_id.is_not(None),
            )
            .distinct()
        )
    ).all()
    by_value: dict[tuple[str, str], set[uuid.UUID]] = {}
    for kind, value, asset_id in pairs:
        by_value.setdefault((kind, value), set()).add(asset_id)
    concerned = {a for holders in by_value.values() if len(holders) > 1 for a in holders} | assets
    rows = (
        await db.execute(
            select(OrganizationAsset.id, OrganizationAsset.canonical_key, OrganizationAsset.possible_matches).where(
                OrganizationAsset.id.in_(concerned)
            )
        )
    ).all()
    canon = {asset_id: key for asset_id, key, _m in rows}
    # The strong-key hints the match wrote (#4229) are kept ahead of the weak ones recomputed here.
    strong = {asset_id: [h for h in (m or []) if h.get("kind") not in weak] for asset_id, _k, m in rows}
    apart = await split_assets(db, organization_id)
    # Off the event loop (#4152): on a whole-organization rebuild this loop held the web worker 3-5 s.
    hints = await asyncio.to_thread(weak_key_hints, by_value, canon, concerned, apart)
    for start, (asset_id, items) in enumerate(hints.items()):
        if asset_id in canon:
            await db.execute(
                update(OrganizationAsset)
                .where(OrganizationAsset.id == asset_id)
                .values(possible_matches=[*strong.get(asset_id, []), *items])
            )
        if start % _YIELD_EVERY == _YIELD_EVERY - 1:
            await asyncio.sleep(0)


async def split_assets(db: AsyncSession, organization_id: uuid.UUID) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Each canonical asset with the others an administrator split it from (#6616): only the split records are read."""
    decisions = await store.load_decisions(db, organization_id)
    refs = sorted({(ref.source, ref.external_id) for pair in decisions.splits for ref in pair})
    held: dict[uuid.UUID, list[identity.RecordRef]] = {}
    rec = OrganizationAssetRecord
    for start in range(0, len(refs), IN_CHUNK):
        rows = await db.execute(
            select(rec.asset_id, rec.source, rec.external_id).where(
                rec.organization_id == organization_id,
                rec.asset_id.is_not(None),
                tuple_(rec.source, rec.external_id).in_(refs[start : start + IN_CHUNK]),
            )
        )
        for asset_id, source, external_id in rows.all():
            held.setdefault(asset_id, []).append(identity.RecordRef(source, external_id))
    return identity.split_pairs(held, decisions)


#: Rows a rebuild writes between two turns it hands back to the event loop (#4152).
_YIELD_EVERY = 200


def weak_key_hints(
    by_value: Mapping[tuple[str, str], set[uuid.UUID]],
    canon: Mapping[uuid.UUID, str],
    concerned: Iterable[uuid.UUID],
    apart: Mapping[uuid.UUID, set[uuid.UUID]] | None = None,
) -> dict[uuid.UUID, list[dict[str, str]]]:
    """The weak-key hints of each *concerned* asset (pure, #4152): for every weak identifier value two or
    more assets hold, one ``{kind, value, with}`` per other holder, ordered by value then canonical key,
    each hint once. A membership set replaces the list scan and the holders of a value are ordered once
    (one canonical-key read per holder), so the cost is linear in the hints. *apart*: the assets an
    administrator split each asset from, never named (#6616)."""
    hints: dict[uuid.UUID, list[dict[str, str]]] = {a: [] for a in concerned}
    seen: dict[uuid.UUID, set[tuple[str, str, str]]] = {a: set() for a in hints}
    for (kind, value), holders in sorted(by_value.items()):
        ordered = sorted(((canon.get(a, ""), a) for a in holders), key=lambda pair: pair[0])
        for here in holders:
            bucket, keys = hints.setdefault(here, []), seen.setdefault(here, set())
            split = (apart or {}).get(here, ())
            for with_key, there in ordered:
                if there == here or there in split:
                    continue
                key = (kind, value, with_key)
                if key not in keys:
                    keys.add(key)
                    bucket.append({"kind": kind, "value": value, "with": with_key})
    return hints


async def _hold_software(db: AsyncSession, assets: Iterable[uuid.UUID]) -> bool:
    """Whether one of *assets* has an installation: only then can a write to them change the software entity (#6822)."""
    ids = list(assets)
    if not ids:
        return False
    installed = select(OrganizationAssetSoftware.id).where(OrganizationAssetSoftware.asset_id.in_(ids)).limit(1)
    return (await db.execute(installed)).first() is not None


async def _sync_software(db: AsyncSession, organization_id: uuid.UUID) -> None:
    """Bring the software entity in line with the installations, with the dependency edges of each asset.

    The edges come from each canonical asset's merged software (its records'
    inline software and SBOM documents), per asset as a full rebuild computes
    them: a ``bundled_in`` or ``depends_on`` label resolves only within the
    asset that carries it.
    """
    from app.services.inventory import software_store

    sboms = await store.load_sboms(db, organization_id)
    by_asset: dict[uuid.UUID, list[identity.SourceRecord]] = {}
    for record in (
        await db.execute(
            select(OrganizationAssetRecord).where(
                OrganizationAssetRecord.organization_id == organization_id,
                OrganizationAssetRecord.asset_id.is_not(None),
            )
        )
    ).scalars():
        source = _source_record(record)
        by_asset.setdefault(record.asset_id, []).append(source)  # type: ignore[arg-type]
    # Pure and CPU-bound over every asset (#4152): off the event loop.
    edges, types = await asyncio.to_thread(
        lambda: _software_edges_and_types([store.software_records(records, sboms) for records in by_asset.values()])
    )
    await software_store.sync_software(db, organization_id, edges, types)


def _software_edges_and_types(
    by_asset: list[list[identity.SourceRecord]],
) -> tuple[list[Any], Any]:
    """The dependency edges and the declared software types of each asset's merged software (pure)."""
    from app.services.inventory import software_store

    merged = [identity.merge_software(records) for records in by_asset]
    edges = [edge for software in merged for edge in software_store.dependency_edges(software)]
    # Software as an entity (#1495): the type the sources declare (library, operating system, ...).
    types = software_store.software_types(soft for software in merged for soft in software)
    return edges, types


async def rebuild_from_records(db: AsyncSession, organization_id: uuid.UUID, *, locked: bool = False) -> int:
    """Rebuild the organization's canonical store from all its records (an identity settings change, an admin)."""
    if not locked:
        await _lock(db, organization_id)
    known = _as_map(
        (
            await db.execute(
                select(OrganizationAsset.canonical_key, OrganizationAsset.id).where(
                    OrganizationAsset.organization_id == organization_id
                )
            )
        ).all()
    )
    was: dict[uuid.UUID, uuid.UUID] = _as_map(
        (
            await db.execute(
                select(OrganizationAssetRecord.id, OrganizationAssetRecord.asset_id).where(
                    OrganizationAssetRecord.organization_id == organization_id,
                    OrganizationAssetRecord.asset_id.is_not(None),
                )
            )
        ).all()
    )
    # The all-zero device id an older release kept as a key (#6627) names no machine.
    await db.execute(
        delete(OrganizationAssetIdentifier).where(
            OrganizationAssetIdentifier.organization_id == organization_id,
            OrganizationAssetIdentifier.kind == "device_id",
            OrganizationAssetIdentifier.value.in_(identity.NO_DEVICE_IDS),
        )
    )
    await db.execute(
        update(OrganizationAssetRecord)
        .where(OrganizationAssetRecord.organization_id == organization_id)
        .values(asset_id=None)
    )
    await db.execute(delete(OrganizationAsset).where(OrganizationAsset.organization_id == organization_id))
    records = list(
        (
            await db.execute(
                select(OrganizationAssetRecord).where(OrganizationAssetRecord.organization_id == organization_id)
            )
        ).scalars()
    )
    written = await _write_things(db, organization_id, records, known)
    await _refresh_possible_matches(db, organization_id, written)
    await _sync_software(db, organization_id)
    parted = await _follow_moves(db, organization_id, records, was, known)
    # A rebuild checks every owner row of the organization: the orphans an older release left go too.
    from app.services.inventory import asset_owners as owners

    await owners.drop_gone_subjects(db, organization_id)
    # #7272: how many assets the rules of this release split, read on a live platform after an upgrade.
    logger.info(
        "Asset store of %s rebuilt: %d asset(s) before, %d after, %d split",
        organization_id,
        len(known),
        len(written),
        parted,
    )
    return len(written)


# ── The profile save of one release: an old client's lists become row writes ──


async def apply_profile_lists(
    db: AsyncSession,
    organization_id: uuid.UUID,
    profile: Any,
    *,
    origin: str,
    actor: str,
    profile_version: int | None = None,
    remove_missing: bool = True,
) -> WriteResult | None:
    """Turn the ``assets_exposure`` of a saved *profile* into row writes against the records.

    *remove_missing* false keeps the stored records the list does not hold:
    a list read from the records past the 5,000 cap of the profile model is
    a page, not the whole inventory, so nothing it lacks is deleted.

    *profile_version* is the version ``save_version`` is about to write: the
    records are marked as having seen it, so the next read does not diff it again.

    The compat path of ``PUT /organization`` (and every writer still on
    ``save_version``): a row whose ``(source, external_id)`` is stored is updated
    when it differs, a new row is created, a stored record the list no longer
    holds is deleted. A hand row without ``external_id`` is matched by name
    among the hand records, else created; the id it gets is written back on
    *profile*, so the next save matches it exactly. ``None`` when *profile* has
    no asset list (a tracked organization's profile). Only the rows that differ
    are written, logged and re-matched.
    """
    from app.services.organization.profile import HAND_SOURCES

    rows = getattr(profile, "assets_exposure", None)
    if rows is None:
        return None
    await ensure_records(db, organization_id)
    await _lock(db, organization_id)
    if profile_version is not None:
        await mark_version(db, organization_id, profile_version)
    gone_groups = await _apply_profile_groups(
        db, organization_id, getattr(profile, "asset_groups", None) or [], origin=origin, actor=actor
    )
    rec = OrganizationAssetRecord
    stored_refs = {
        (s, e): (i, n)
        for i, s, e, n in (
            await db.execute(
                select(rec.id, rec.source, rec.external_id, rec.name_key).where(rec.organization_id == organization_id)
            )
        ).all()
    }
    by_hand_name: dict[str, list[str]] = {}
    for (source, external_id), (_id, name_key) in stored_refs.items():
        if source in HAND_SOURCES:
            by_hand_name.setdefault(name_key, []).append(external_id)
    wanted: set[tuple[str, str]] = set()
    payload: list[dict[str, Any]] = []
    modelled: set[tuple[str, str]] = set()
    for row in rows:
        value = row.model_dump(mode="json") if hasattr(row, "model_dump") else dict(row)
        source = str(value.get("source") or "manual").strip().lower() or "manual"
        if not value.get("external_id"):
            free = [e for e in by_hand_name.get(_key(value.get("name")), []) if (source, e) not in wanted]
            value["external_id"] = free[0] if free and source in HAND_SOURCES else str(uuid.uuid4())
            if hasattr(row, "external_id"):
                row.external_id = value["external_id"]
        wanted.add((source, value["external_id"]))
        if hasattr(row, "model_dump"):
            modelled.add((source, value["external_id"]))
        payload.append(value)
    gone = [i for ref, (i, _n) in stored_refs.items() if ref not in wanted] if remove_missing else []
    result = WriteResult()
    for start in range(0, len(payload), MAX_BATCH):
        part = await upsert_records(
            db,
            organization_id,
            payload[start : start + MAX_BATCH],
            origin=origin,
            actor=actor,
            keep_software=frozenset(modelled),
        )
        result.created += part.created
        result.updated += part.updated
        result.unchanged += part.unchanged
    for start in range(0, len(gone), MAX_BATCH):
        result.removed += await delete_records(
            db, organization_id, gone[start : start + MAX_BATCH], origin=origin, actor=actor
        )
    for group_id in gone_groups:
        await delete_group(db, organization_id, group_id, origin=origin, actor=actor)
    return result


async def _apply_profile_groups(
    db: AsyncSession, organization_id: uuid.UUID, groups: Sequence[Any], *, origin: str, actor: str
) -> list[uuid.UUID]:
    """Upsert the groups of an old client's ``asset_groups`` (by source and id, else by name); answer the gone ones.

    Written before the assets, so an asset naming a new group finds it; the
    groups the list no longer holds are answered for deletion after the assets.
    """
    stored = list(
        (
            await db.execute(
                select(OrganizationAssetGroup).where(OrganizationAssetGroup.organization_id == organization_id)
            )
        ).scalars()
    )
    by_ref = {(g.source, g.external_id): g for g in stored}
    by_name = {g.name_key: g for g in stored}
    kept: set[uuid.UUID] = set()
    for row in groups:
        value = row.model_dump(mode="json") if hasattr(row, "model_dump") else dict(row)
        source = str(value.get("source") or "manual").strip().lower() or "manual"
        found = by_ref.get((source, str(value.get("external_id") or ""))) if value.get("external_id") else None
        found = found or by_name.get(_key(value.get("name"))[:200])
        if found is not None and value == group_row(found):
            kept.add(found.id)
            continue
        group = await upsert_group(
            db,
            organization_id,
            value,
            origin=origin,
            actor=actor,
            group_id=found.id if found is not None else None,
        )
        kept.add(group.id)
        if hasattr(row, "external_id") and not getattr(row, "external_id", ""):
            row.external_id = group.external_id
    return [g.id for g in stored if g.id not in kept]


# ── The agent row tools (upsert_inventory_rows, remove_inventory_rows) ──


def _section_model(section: str) -> tuple[Any, Any]:
    if section == "assets":
        return OrganizationAssetRecord, record_row
    if section == "asset_groups":
        return OrganizationAssetGroup, group_row
    raise RecordError("section must be assets or asset_groups")


async def rows_by_ref(
    db: AsyncSession, organization_id: uuid.UUID, section: str, refs: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], dict[str, Any]]:
    """The stored rows of *section* that *refs* ``(source, external_id)`` name, as profile rows."""
    model, as_row = _section_model(section)
    await ensure_records(db, organization_id)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    unique = list(dict.fromkeys(refs))
    for start in range(0, len(unique), 1000):
        chunk = unique[start : start + 1000]
        for item in (
            await db.execute(
                select(model).where(
                    model.organization_id == organization_id,
                    tuple_(model.source, model.external_id).in_(chunk),
                )
            )
        ).scalars():
            out[(item.source, item.external_id)] = as_row(item)
    return out


async def record_ids(
    db: AsyncSession, organization_id: uuid.UUID, refs: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], uuid.UUID]:
    """The id of each asset record *refs* ``(source, external_id)`` name; an unknown one is left out (#7561)."""
    rec = OrganizationAssetRecord
    unique = list(dict.fromkeys(refs))
    out: dict[tuple[str, str], uuid.UUID] = {}
    for start in range(0, len(unique), IN_CHUNK):
        rows = await db.execute(
            select(rec.source, rec.external_id, rec.id).where(
                rec.organization_id == organization_id,
                tuple_(rec.source, rec.external_id).in_(unique[start : start + IN_CHUNK]),
            )
        )
        out.update({(str(source), str(external_id)): record_id for source, external_id, record_id in rows.all()})
    return out


async def name_owners(
    db: AsyncSession, organization_id: uuid.UUID, section: str, names: Iterable[str], *, source: str
) -> dict[str, str]:
    """The name keys among *names* a stored row already holds, mapped to its source.

    An asset of another source with the same name is a second record of the
    same thing (the store merges them): only *source*'s own records clash.
    Any group with the name clashes (one group per name).
    """
    model, _ = _section_model(section)
    keys = list({_key(n)[:200] for n in names if _key(n)})
    out: dict[str, str] = {}
    for start in range(0, len(keys), 1000):
        query = select(model.name_key, model.source).where(
            model.organization_id == organization_id, model.name_key.in_(keys[start : start + 1000])
        )
        if section == "assets":
            query = query.where(model.source == source)
        out.update(_as_map((await db.execute(query)).all()))
    return out


async def source_refs(
    db: AsyncSession, organization_id: uuid.UUID, section: str, source: str
) -> list[tuple[str, str, str]]:
    """``(external_id, name, sync_id)`` of every row of *section* from *source* (an import's gone rows).

    Three short columns per row, read by index: a sync of a million rows never
    loads their fields.
    """
    model, _ = _section_model(section)
    rows = await db.execute(
        select(model.external_id, model.name, model.sync_id).where(
            model.organization_id == organization_id, model.source == source
        )
    )
    return [(str(e), str(n), str(s or "")) for e, n, s in rows.all()]


async def missing_refs(db: AsyncSession, organization_id: uuid.UUID, source: str) -> set[str]:
    """The external ids of the records of *source* marked as no longer returned (#6723)."""
    rec = OrganizationAssetRecord
    rows = await db.execute(
        select(rec.external_id).where(
            rec.organization_id == organization_id, rec.source == source, rec.missing_since.is_not(None)
        )
    )
    return {str(e) for e in rows.scalars()}


async def mark_missing(
    db: AsyncSession,
    organization_id: uuid.UUID,
    source: str,
    *,
    sync_id: str,
    missing: Sequence[str],
    returned: Sequence[str],
    now: datetime | None = None,
) -> int:
    """Mark the records of *source* a complete read no longer returned, clear those it returned; how many are new (#6723).

    A record is marked only while *sync_id* is the sync that last wrote it: the records of another sync of the
    source, of an import or of a person are never marked here, even one that changed hands since the plan. The first
    date is kept. The mark is no edit of the record: its version, its author and its change log do not move.
    """
    if not missing and not returned:
        return 0
    await _lock(db, organization_id)
    rec = OrganizationAssetRecord
    stamp = now or datetime.now(UTC)
    held = (rec.organization_id == organization_id, rec.source == source)
    marked = 0
    for start in range(0, len(missing) if sync_id else 0, IN_CHUNK):
        done = await db.execute(
            update(rec)
            .where(
                *held,
                rec.sync_id == sync_id,
                rec.missing_since.is_(None),
                rec.external_id.in_(list(missing[start : start + IN_CHUNK])),
            )
            .values(missing_since=stamp, updated_at=rec.updated_at)
            .returning(rec.id)
            .execution_options(synchronize_session=False)
        )
        marked += len(done.all())
    for start in range(0, len(returned), IN_CHUNK):
        await db.execute(
            update(rec)
            .where(*held, rec.external_id.in_(list(returned[start : start + IN_CHUNK])))
            .values(missing_since=None, updated_at=rec.updated_at)
            .execution_options(synchronize_session=False)
        )
    return marked


async def write_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    section: str,
    values: Sequence[Mapping[str, Any]],
    *,
    origin: str,
    actor: str,
) -> WriteResult:
    """Write validated rows of *section* by ``(source, external_id)``: the records or the groups they name."""
    if section == "assets":
        return await upsert_records(db, organization_id, values, origin=origin, actor=actor)
    _section_model(section)
    result = WriteResult()
    refs = list({(str(v["source"]), str(v["external_id"])) for v in values})
    stored: dict[tuple[str, str], OrganizationAssetGroup] = {}
    if refs:
        query = select(OrganizationAssetGroup).where(
            OrganizationAssetGroup.organization_id == organization_id,
            tuple_(OrganizationAssetGroup.source, OrganizationAssetGroup.external_id).in_(refs),
        )
        stored = {(g.source, g.external_id): g for g in (await db.execute(query)).scalars()}
    for value in values:
        found = stored.get((str(value["source"]), str(value["external_id"])))
        group = await upsert_group(
            db, organization_id, value, origin=origin, actor=actor, group_id=found.id if found is not None else None
        )
        (result.updated if found is not None else result.created).append(group.id)
    return result


async def remove_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    section: str,
    refs: Sequence[tuple[str, str]],
    *,
    origin: str,
    actor: str,
) -> list[uuid.UUID]:
    """Delete the rows of *section* that *refs* ``(source, external_id)`` name (an unknown ref is skipped)."""
    model, _ = _section_model(section)
    if not refs:
        return []
    unique = list(dict.fromkeys(refs))
    ids: list[uuid.UUID] = []
    for start in range(0, len(unique), 1000):
        ids.extend(
            (
                await db.execute(
                    select(model.id).where(
                        model.organization_id == organization_id,
                        tuple_(model.source, model.external_id).in_(unique[start : start + 1000]),
                    )
                )
            ).scalars()
        )
    if section == "assets":
        # Removals are chunked like writes: an import or sync whose gone set passes
        # MAX_BATCH deletes in batches instead of failing on every run.
        removed: list[uuid.UUID] = []
        for start in range(0, len(ids), MAX_BATCH):
            removed.extend(
                await delete_records(db, organization_id, ids[start : start + MAX_BATCH], origin=origin, actor=actor)
            )
        return removed
    for group_id in ids:
        await delete_group(db, organization_id, group_id, origin=origin, actor=actor)
    return ids


async def purge_refs(
    db: AsyncSession, organization_id: uuid.UUID, section: str, source: str, *, sync_id: str = ""
) -> list[tuple[str, str]]:
    """The ``(source, external_id)`` of the rows of *section* that *source* wrote, read in the records (#5395).

    With *sync_id*, only the rows that sync wrote and the rows of that source no live sync stamped (empty stamp).
    The source is compared lower-cased, as :func:`app.services.inventory.sources.source_key` keys it.
    """
    model, _ = _section_model(section)
    query = select(model.source, model.external_id).where(
        model.organization_id == organization_id, func.lower(model.source) == source.strip().lower()
    )
    if sync_id:
        query = query.where(or_(model.sync_id == sync_id, model.sync_id == ""))
    return [(str(s), str(e)) for s, e in (await db.execute(query)).all()]


# ── Reads ─────────────────────────────────────────────────────────────


async def asset_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    limit: int = 1000,
    after: tuple[str, uuid.UUID] | None = None,
    category: str | None = None,
    source: str | None = None,
    sync_id: str | None = None,
) -> list[OrganizationAssetRecord]:
    """One keyset page of records, ordered by name then id; pass the last ``(name_key, id)`` as *after*."""
    rec = OrganizationAssetRecord
    query = select(rec).where(rec.organization_id == organization_id)
    if category:
        query = query.where(rec.category == category)
    if source:
        query = query.where(rec.source == source)
    if sync_id is not None:
        query = query.where(rec.sync_id == sync_id)
    if after is not None:
        query = query.where(or_(rec.name_key > after[0], and_(rec.name_key == after[0], rec.id > after[1])))
    query = query.order_by(rec.name_key, rec.id).limit(max(1, min(limit, MAX_BATCH)))
    return list((await db.execute(query)).scalars())


async def profile_lists(
    db: AsyncSession, organization_id: uuid.UUID, *, cap: int | None = 5000
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """``(assets_exposure, asset_groups, truncated)`` built from the tables, for the readers of one release.

    ``cap=None`` reads every record by keyset pages of :data:`MAX_BATCH` (an outbound sync, #3923).
    """
    if cap is None:
        page: list[OrganizationAssetRecord] = []
        after: tuple[str, uuid.UUID] | None = None
        while True:
            batch = await asset_rows(db, organization_id, limit=MAX_BATCH, after=after)
            page.extend(batch)
            if len(batch) < MAX_BATCH:
                break
            after = (batch[-1].name_key, batch[-1].id)
        cap = len(page)
    else:
        page = await asset_rows(db, organization_id, limit=cap + 1)
    groups = list(
        (
            await db.execute(
                select(OrganizationAssetGroup)
                .where(OrganizationAssetGroup.organization_id == organization_id)
                .order_by(OrganizationAssetGroup.name_key)
            )
        ).scalars()
    )
    return [record_row(r) for r in page[:cap]], [group_row(g) for g in groups], len(page) > cap


async def group_detail(db: AsyncSession, organization_id: uuid.UUID, group: OrganizationAssetGroup) -> dict[str, Any]:
    """One group as the row API answers it, with its distinct asset count (``member_count``, #1556)."""
    member, rec = OrganizationAssetGroupMember, OrganizationAssetRecord
    count = (
        await db.execute(
            select(func.count(func.distinct(func.coalesce(rec.asset_id, rec.id))))
            .select_from(member)
            .join(rec, rec.id == member.record_id)
            .where(member.group_id == group.id, rec.organization_id == organization_id)
        )
    ).scalar()
    return {**group_out(group), "member_count": int(count or 0)}


#: The facets of the Asset groups tab's filter panel (#5261): the column or ``fields`` key of each. No ``owner``:
#: the tab's Owner column shows the owner set on the group (#5310), never the synced ``fields.owner`` text, so a
#: facet on that text would offer values the column never shows.
GROUP_FACET_FIELDS: tuple[str, ...] = ("source", "environment", "internet_facing")


def _group_facet_column(name: str) -> Any:
    if name == "source":
        # A group typed before sources were stamped holds an empty source: it reads ``manual``, as the tab shows it.
        return func.coalesce(func.nullif(OrganizationAssetGroup.source, ""), "manual")
    if name == "internet_facing":
        # No exposure stored reads ``unknown``, as the tab's Exposure column words it.
        return func.coalesce(func.nullif(OrganizationAssetGroup.fields[name].astext, ""), "unknown")
    return func.coalesce(OrganizationAssetGroup.fields[name].astext, "")


def _group_where(
    organization_id: uuid.UUID, filters: Mapping[str, Sequence[str]] | None = None, *, skip: str = ""
) -> list[Any]:
    """The clauses of a group list: each picked facet (any of its values) but *skip*."""
    where: list[Any] = [OrganizationAssetGroup.organization_id == organization_id]
    for name, values in (filters or {}).items():
        picked = [str(v).strip() for v in values or () if str(v or "").strip()]
        if name in GROUP_FACET_FIELDS and name != skip and picked:
            where.append(_group_facet_column(name).in_(picked))
    return where


async def group_facets(
    db: AsyncSession, organization_id: uuid.UUID, *, filters: Mapping[str, Sequence[str]] | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Each value the Asset groups tab filters on with its group count (#5261), as ``asset_facets`` does."""
    facets: dict[str, list[dict[str, Any]]] = {}
    for name in GROUP_FACET_FIELDS:
        column = _group_facet_column(name)
        rows = (
            await db.execute(
                select(column, func.count())
                .where(*_group_where(organization_id, filters, skip=name), column != "")
                .group_by(column)
                .order_by(column)
                .limit(200)
            )
        ).all()
        facets[name] = [{"value": str(value), "count": int(count)} for value, count in rows]
    return facets


async def groups_out(
    db: AsyncSession, organization_id: uuid.UUID, *, filters: Mapping[str, Sequence[str]] | None = None
) -> list[dict[str, Any]]:
    """Every asset group as the row API answers it, by name, with its distinct asset count (``member_count``).

    *filters* keeps the groups of the picked values of :data:`GROUP_FACET_FIELDS` (the filter panel, #5261).
    """
    members = await group_member_counts(db, organization_id)
    groups = (
        await db.execute(
            select(OrganizationAssetGroup)
            .where(*_group_where(organization_id, filters))
            .order_by(OrganizationAssetGroup.name_key)
        )
    ).scalars()
    return [{**group_out(g), "member_count": int(members.get(g.id, 0))} for g in groups]


async def list_counts(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, int]:
    """``{assets_exposure, asset_groups}``: how many records and groups the organization holds (two counts)."""
    out: dict[str, int] = {}
    for name, model in (("assets_exposure", OrganizationAssetRecord), ("asset_groups", OrganizationAssetGroup)):
        out[name] = int(
            (
                await db.execute(
                    select(func.count()).select_from(model).where(model.organization_id == organization_id)
                )
            ).scalar()
            or 0
        )
    return out


async def counts(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, Any]:
    """Source RECORDS by category, criticality and internet exposure; ``total`` is the record count.

    One per record: an asset two sources hold counts twice. Distinct assets per value are
    ``inventory.query.asset_breakdowns`` (#5424).
    """
    rec = OrganizationAssetRecord
    out: dict[str, Any] = {}
    for column in (rec.category, rec.criticality, rec.internet_facing):
        rows = (
            await db.execute(
                select(column, func.count()).where(rec.organization_id == organization_id).group_by(column)
            )
        ).all()
        out[column.key] = {str(k): int(n) for k, n in rows}
    out["total"] = sum(out["category"].values())
    return out


async def changes(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    entity_id: uuid.UUID | None = None,
    since: datetime | None = None,
    before_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """The change log, newest first (one asset record or group with *entity_id*); page with *before_id*."""
    chg = OrganizationAssetChange
    query = select(chg).where(chg.organization_id == organization_id)
    if entity_id is not None:
        query = query.where(chg.entity_id == entity_id)
    if since is not None:
        query = query.where(chg.at >= since)
    if before_id is not None:
        query = query.where(chg.id < before_id)
    rows = list((await db.execute(query.order_by(chg.id.desc()).limit(max(1, min(limit, 200))))).scalars())
    assets = await _record_assets(db, organization_id, {c.entity_id for c in rows if c.entity == "record"})
    out: list[dict[str, Any]] = []
    for c in rows:
        row: dict[str, Any] = {
            "id": c.id,
            "entity": c.entity,
            "entity_id": str(c.entity_id),
            "op": c.op,
            "origin": c.origin,
            "actor": c.actor,
            "before": c.before,
            "after": c.after,
            "at": c.at.isoformat(),
        }
        if c.entity == "record":
            row.update(assets.get(c.entity_id) or _gone_record_asset(c.before))
        out.append(row)
    return out


async def _record_assets(
    db: AsyncSession, organization_id: uuid.UUID, record_ids: set[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """The merged asset each live record belongs to: ``asset_id``, ``asset_name``, ``source``, ``external_id`` (#2702)."""
    if not record_ids:
        return {}
    rec = OrganizationAssetRecord
    rows = (
        await db.execute(
            select(rec.id, rec.asset_id, rec.name, rec.source, rec.external_id, OrganizationAsset.name)
            .outerjoin(OrganizationAsset, OrganizationAsset.id == rec.asset_id)
            .where(rec.organization_id == organization_id, rec.id.in_(list(record_ids)))
        )
    ).all()
    return {
        record_id: {
            "asset_id": str(asset_id) if asset_id is not None else None,
            "asset_name": asset_name or record_name,
            "source": source,
            "external_id": external_id,
        }
        for record_id, asset_id, record_name, source, external_id, asset_name in rows
    }


def _gone_record_asset(before: Mapping[str, Any] | None) -> dict[str, Any]:
    """What a deleted record's change still names: no asset id, the name, source and external id it had."""
    held = before or {}
    return {
        "asset_id": None,
        "asset_name": held.get("name"),
        "source": held.get("source"),
        "external_id": held.get("external_id"),
    }


async def restore(
    db: AsyncSession, organization_id: uuid.UUID, change_ids: Sequence[int], *, actor: str
) -> WriteResult:
    """Undo record changes: a delete comes back, an update gets its ``before`` fields, a create is removed."""
    if len(change_ids) > MAX_BATCH:
        raise RecordError(f"at most {MAX_BATCH} changes per call")
    rows = list(
        (
            await db.execute(
                select(OrganizationAssetChange)
                .where(
                    OrganizationAssetChange.organization_id == organization_id,
                    OrganizationAssetChange.id.in_(list(change_ids)),
                    OrganizationAssetChange.entity == "record",
                )
                .order_by(OrganizationAssetChange.id.desc())
            )
        ).scalars()
    )
    result = WriteResult()
    for change in rows:
        if change.op == "delete" and change.before:
            res = await upsert_records(db, organization_id, [change.before], origin="restore", actor=actor)
            result.created += res.created
            result.updated += res.updated
        elif change.op == "update" and change.before is not None:
            try:
                record = await get_record(db, organization_id, change.entity_id)
            except RecordNotFoundError:
                continue
            await update_record(db, organization_id, record.id, change.before, origin="restore", actor=actor)
            result.updated.append(record.id)
        elif change.op == "create":
            result.removed += await delete_records(
                db, organization_id, [change.entity_id], origin="restore", actor=actor
            )
    return result
