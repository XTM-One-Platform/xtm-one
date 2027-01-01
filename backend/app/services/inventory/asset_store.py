# SPDX-License-Identifier: Apache-2.0

"""The canonical asset store of the organization context (#1178, S2): build and read.

The identity engine (``organization_asset_identity``, S1) is pure; this module
persists its answer in ``models/organization_asset.py`` and answers the reads:

- :func:`rebuild_from_profile` turns the ``assets_exposure`` rows of an
  organization's current profile into canonical assets (one per real thing,
  with every source record, every field's per-source values and the merged
  software), replacing what the store held for that organization. The profile
  caps its rows at 5,000, so a rebuild is bounded.
- :func:`ensure_built` rebuilds only when the store was built from an older
  profile version (or never): the migration backfills nothing, the first read
  after a save builds the store, so an existing profile keeps working.
- :func:`list_assets`, :func:`get_asset` and :func:`assets_of_software` are the
  paginated reads of the API (``GET /api/v1/inventory/assets``).

- :func:`record_decision` and :func:`remove_decision` keep an administrator's
  merge (records that are one asset) or split (two records never one asset);
  every rebuild applies them (``organization_asset_decisions``, S3).
- :func:`ensure_built` makes sure the store is built (since #1543 every
  row write of ``organization_asset_records`` refreshes its own identity
  clusters, so this is one indexed probe after the first build).
- The software the assets run is read as Software entities by
  ``organization_software_store`` (#1495); the software read it replaced is gone.

Since #1543 the asset records are the source of the rows; the store is their canonical view.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from itertools import islice
from typing import Any

from sqlalchemy import DateTime, String, and_, case, cast, func, insert, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.organization_asset import (
    OrganizationAsset,
    OrganizationAssetDecision,
    OrganizationAssetSbom,
    OrganizationAssetSoftware,
    OrganizationAssetSource,
    OrganizationSoftwareVersion,
)
from app.models.organization_asset_record import (
    OrganizationAssetGroup,
    OrganizationAssetGroupMember,
    OrganizationAssetRecord,
)
from app.models.organization_profile import OrganizationProfileRecord
from app.services.inventory import asset_identity as identity
from app.services.inventory import lifecycle
from app.services.inventory.source_catalog import INVENTORY_SOURCES

logger = logging.getLogger(__name__)

#: The most rows a page answers; a larger ``limit`` is clamped.
MAX_PAGE = 200


def _key(value: str) -> str:
    return " ".join(str(value or "").split()).casefold()


def _seen(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _cut(value: Any, size: int) -> str:
    return str(value or "").strip()[:size]


#: The key of a canonical source record's ``fields`` that says a later record of its EDR replaced it (#6627).
REPLACED = "replaced"


def replaced_clause(asset_id: Any, source: Any, external_id: Any) -> Any:
    """Whether the source record ``(source, external_id)`` of the asset *asset_id* was replaced by a later one (#6627)."""
    held = aliased(OrganizationAssetSource)
    return (
        select(held.id)
        .where(
            held.asset_id == asset_id,
            held.source == source,
            held.external_id == external_id,
            held.fields.has_key(REPLACED),
        )
        .exists()
    )


def software_records(
    records: Sequence[identity.SourceRecord], sboms: Mapping[identity.RecordRef, Sequence[identity.SourceRecord]]
) -> list[identity.SourceRecord]:
    """What one asset's software is merged from: its *records* and the documents anchored on them.

    A replaced record (#6627) lists what the computer ran before: its own software and the list its source wrote
    for it are left out; an SBOM or a person's list anchored on it stays.
    """
    replaced = identity.replaced_refs(records)
    return [
        *(r for r in records if r.ref not in replaced),
        *(
            doc
            for r in records
            for doc in sboms.get(r.ref, ())
            if r.ref not in replaced or doc.source not in ENDPOINT_SOFTWARE_FORMATS
        ),
    ]


def canonical_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    precedence: Mapping[str, Sequence[str]] | None = None,
    key_order: Sequence[str] | None = None,
    decisions: identity.Decisions | None = None,
    sboms: Mapping[identity.RecordRef, Sequence[identity.SourceRecord]] | None = None,
) -> list[dict[str, Any]]:
    """The canonical assets of profile *rows*: what :func:`rebuild_from_profile` writes (pure, testable).

    Each answer holds ``canonical_key``, ``name``, ``fields`` (field ->
    ``FieldValue.as_dict()``), ``merged_on``, ``possible_matches``,
    ``sources`` (one per record) and ``software`` (``merge_software``).
    *sboms* maps a source record to the SBOM documents imported on it (source
    ``sbom``): their software joins the asset holding that record, whatever it
    was merged with; an SBOM on a record no longer present is left out.
    *key_order* and *precedence* are the organization's ``asset_identity``
    settings (:func:`identity_settings`); empty keeps the engine's defaults.
    A source record another one replaced (#6627) says so in its ``fields`` (:data:`REPLACED`).
    """
    sboms = sboms or {}
    records = [identity.section_record("assets", row, index=i) for i, row in enumerate(rows)]
    out: list[dict[str, Any]] = []
    for thing in identity.match_records(
        records, key_order=tuple(key_order or identity.DEFAULT_KEY_ORDER), decisions=decisions
    ):
        fields = identity.resolve_fields(thing.records, precedence=precedence)
        name = fields.get("name")
        replaced = identity.replaced_refs(thing.records)
        out.append(
            {
                "canonical_key": thing.id,
                "name": str(name.value if name else "")[:300],
                "fields": {k: v.as_dict() for k, v in fields.items()},
                "merged_on": thing.merged_on,
                "possible_matches": thing.possible_matches,
                "explanation": thing.explanation(),
                "sources": [
                    {
                        "source": r.source,
                        "external_id": r.external_id,
                        "identifiers": {k: [str(v) for v in vals if v] for k, vals in r.identifiers.items() if vals},
                        "fields": {**r.fields, REPLACED: True} if r.ref in replaced else r.fields,
                        "last_seen": r.last_seen,
                    }
                    for r in thing.records
                ],
                "software": identity.merge_software(software_records(thing.records, sboms)),
            }
        )
    name_possible_matches(out, decisions)
    return out


def _name_category(row: Mapping[str, Any]) -> tuple[str, str]:
    """A canonical row's normalised name and category: what :func:`name_possible_matches` groups on."""
    category = (row.get("fields") or {}).get("category") or {}
    value = category.get("value") if isinstance(category, Mapping) else ""
    return identity.normalize_identifier("hostname", str(row.get("name") or "")), str(value or "").strip().lower()


#: Most same-name assets one asset names as possible matches (a name shared by hundreds, ``localhost``, stays bounded).
MAX_NAME_MATCHES = identity.MAX_VALUE_MATCHES


def name_possible_matches(rows: list[dict[str, Any]], decisions: identity.Decisions | None = None) -> None:
    """Flag canonical *rows* of one category that share a normalised name as possible matches (#5458), in place.

    A name never merges by itself; but two assets named alike in one category, with no key to join
    or part them, are named to the administrator instead of standing silently apart. A pair the
    administrator split (*decisions*) is never named again (#6616).
    """
    apart = identity.split_pairs(
        {
            row["canonical_key"]: [identity.RecordRef(s["source"], s["external_id"]) for s in row.get("sources") or ()]
            for row in rows
        },
        decisions,
    )
    by_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        name, category = _name_category(row)
        if name:
            by_name.setdefault((name, category), []).append(row)
    for (name, _category), group in by_name.items():
        if len(group) < 2:
            continue
        for row in group:
            split = apart.get(row["canonical_key"], ())
            others = (o for o in group if o is not row and o["canonical_key"] not in split)
            for other in islice(others, MAX_NAME_MATCHES):
                hint = {"kind": "name", "value": name, "with": other["canonical_key"]}
                if hint not in row["possible_matches"]:
                    row["possible_matches"].append(hint)


def identity_settings(profile: Mapping[str, Any] | None) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
    """The key order and per-field precedence the profile's ``asset_identity`` sets (empty: the defaults).

    A stored value that no longer parses keeps the defaults rather than failing a rebuild.
    """
    from app.services.organization.profile import AssetIdentity

    raw = (profile or {}).get("asset_identity") or {}
    try:
        settings = AssetIdentity.model_validate(raw)
    except ValueError:
        settings = AssetIdentity()
    return tuple(settings.key_order), {k: tuple(v) for k, v in settings.precedence.items()}


async def _current(db: AsyncSession, organization_id: uuid.UUID | None) -> OrganizationProfileRecord | None:
    from app.services.organization.profile import current_version

    return await current_version(db, organization_id)


async def rebuild_from_profile(db: AsyncSession, organization_id: uuid.UUID | None = None) -> int:
    """Rebuild the whole store of *organization_id* (the primary when ``None``) from its asset records.

    Since #1543 the records are the source of truth; the name is kept for its
    callers (a merge or split decision, an identity settings change, an admin
    rebuild). Answers the number of canonical assets written (the caller
    commits). No profile yet: the store is emptied and 0 is answered.
    """
    from app.services.inventory import asset_records as records

    org = await records.ensure_records(db, organization_id)
    if org is None:
        return 0
    return await records.rebuild_from_records(db, org)


#: Rows :func:`write_canonical` sends in one INSERT statement (#4152, #4191).
WRITE_CHUNK = 500


def canonical_insert_rows(
    organization_id: uuid.UUID,
    things: Sequence[Mapping[str, Any]],
    known: Mapping[str, uuid.UUID],
    *,
    profile_version: int,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[identity.RecordRef, uuid.UUID]]:
    """The asset, source and installation rows of *things* as plain column dicts (pure, #4191).

    Built in a thread by :func:`write_canonical`: no ORM object per row, so no flush
    listener walks them. Every column is given (the ORM defaults are not applied to a
    Core INSERT). Answers the three row lists and the asset id of every source record.
    """
    stamp = now or datetime.now(UTC)
    assets: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    software: list[dict[str, Any]] = []
    held: dict[identity.RecordRef, uuid.UUID] = {}
    for thing in things:
        asset_id = known.get(thing["canonical_key"]) or uuid.uuid4()
        assets.append(
            {
                "id": asset_id,
                "organization_id": organization_id,
                "canonical_key": thing["canonical_key"],
                "name": thing["name"],
                "name_key": _key(thing["name"])[:300],
                "fields": _jsonable(thing["fields"]),
                "merged_on": thing["merged_on"],
                "possible_matches": thing["possible_matches"],
                "profile_version": profile_version,
                "created_at": stamp,
                "updated_at": stamp,
            }
        )
        for rec in thing["sources"]:
            held[identity.RecordRef(rec["source"], rec["external_id"])] = asset_id
            sources.append(
                {
                    "id": uuid.uuid4(),
                    "organization_id": organization_id,
                    "asset_id": asset_id,
                    "source": _cut(rec["source"], 80),
                    "external_id": _cut(rec["external_id"], 200),
                    "identifiers": rec["identifiers"],
                    "fields": _jsonable(rec["fields"]),
                    "last_seen_at": rec["last_seen"],
                }
            )
        for soft in thing["software"]:
            software.append(
                {
                    "id": uuid.uuid4(),
                    "organization_id": organization_id,
                    "asset_id": asset_id,
                    "vendor": _cut(soft["vendor"], 200),
                    "product": _cut(soft["product"], 200),
                    "vendor_key": _key(soft["vendor"])[:200],
                    "product_key": _key(soft["product"])[:200],
                    "version": _cut(soft["version"], 100) or identity.UNKNOWN_VERSION,
                    "cpe": _cut(soft["cpe"], 300),
                    "purl": _cut(soft["purl"], 500),
                    "raw_vendor": _cut(soft.get("raw_vendor"), 200),
                    "raw_product": _cut(soft.get("raw_product"), 300),
                    "install_date": _cut(soft["install_date"], 40),
                    "bundled_in": _cut(soft.get("bundled_in"), 300),
                    # #4827: the manifests that declare this version, one per line (whole paths only).
                    "manifest_path": _manifest_text(soft.get("manifest_paths")),
                    # #4872: where the version is installed on the asset, one per line (whole paths only).
                    "install_path": _manifest_text(soft.get("install_paths"), 1000),
                    "first_seen_at": _seen(soft["first_seen"]),
                    "last_seen_at": _seen(soft["last_seen"]),
                    "sources": list(soft["sources"]),
                    "software_version_id": None,
                }
            )
    return assets, sources, software, held


async def write_canonical(
    db: AsyncSession,
    organization_id: uuid.UUID,
    things: Sequence[Mapping[str, Any]],
    known: Mapping[str, uuid.UUID],
    *,
    profile_version: int,
) -> dict[identity.RecordRef, uuid.UUID]:
    """Write *things* (:func:`canonical_rows`) as assets with their sources and installations.

    The caller deleted the assets they replace. An asset whose canonical key is in
    *known* keeps that id. Answers the asset id of every source record written.

    Core multi-row INSERTs of :data:`WRITE_CHUNK` rows (#4191): an ORM object per asset,
    source and installation made every flush walk each attribute of each object in the
    session's ``before_flush`` listeners, 2.5-7 s of the web worker's loop held per
    organization sync on a production-sized inventory. The rows are built in a thread;
    the engine guard still strips and redacts every bound string.
    """
    assets, sources, software, held = await asyncio.to_thread(
        canonical_insert_rows, organization_id, things, known, profile_version=profile_version
    )
    for model, rows in (
        (OrganizationAsset, assets),
        (OrganizationAssetSource, sources),
        (OrganizationAssetSoftware, software),
    ):
        for start in range(0, len(rows), WRITE_CHUNK):
            await db.execute(insert(model), rows[start : start + WRITE_CHUNK])
    return held


# ── Administrator decisions: merge and split (S3) ──────────────────────

MERGE = "merge"
SPLIT = "split"
DECISION_KINDS: tuple[str, ...] = (MERGE, SPLIT)
#: Most records one merge may name.
MAX_MERGE_RECORDS = 50


class DecisionError(ValueError):
    """A merge or split the store refuses (the API answers 422 with its message)."""


def _refs(records: Sequence[Mapping[str, Any]]) -> list[identity.RecordRef]:
    refs: list[identity.RecordRef] = []
    for rec in records:
        source = str(rec.get("source") or "").strip().lower()
        external_id = str(rec.get("external_id") or "").strip()
        if not source or not external_id:
            raise DecisionError("each record needs a source and an external_id")
        ref = identity.RecordRef(source, external_id)
        if ref not in refs:
            refs.append(ref)
    return refs


def decisions_of(rows: Sequence[Any]) -> identity.Decisions:
    """The stored *rows* as the engine's :class:`~identity.Decisions` (a malformed row is ignored)."""
    merges: list[frozenset[identity.RecordRef]] = []
    splits: set[frozenset[identity.RecordRef]] = set()
    for row in rows:
        try:
            refs = _refs(getattr(row, "records", None) or [])
        except DecisionError:
            continue
        kind = getattr(row, "kind", "")
        if kind == MERGE and len(refs) >= 2:
            merges.append(frozenset(refs))
        elif kind == SPLIT and len(refs) == 2:
            splits.add(frozenset(refs))
    return identity.Decisions(merges=tuple(merges), splits=frozenset(splits))


async def load_decisions(db: AsyncSession, organization_id: uuid.UUID) -> identity.Decisions:
    rows = (
        (
            await db.execute(
                select(OrganizationAssetDecision)
                .where(OrganizationAssetDecision.organization_id == organization_id)
                .order_by(OrganizationAssetDecision.created_at, OrganizationAssetDecision.id)
            )
        )
        .scalars()
        .all()
    )
    return decisions_of(rows)


#: The address ``identity.section_record`` gives a row typed by hand (no ``external_id``):
#: its position in the section, which moves when a row above it is removed.
_POSITIONAL_ID = re.compile(r"row-\d+")


def check_decision(kind: str, records: Sequence[Mapping[str, Any]]) -> list[identity.RecordRef]:
    """The records of a merge or split, checked (``DecisionError`` on a bad request).

    A record addressed by its position (a row typed by hand, ``row-<index>``) is
    refused: a stored decision on it would apply to another row once the list
    changes. Such a row gets an ``external_id`` first.
    """
    if kind not in DECISION_KINDS:
        raise DecisionError(f"kind must be one of {', '.join(DECISION_KINDS)}")
    refs = _refs(records)
    positional = [r.label() for r in refs if _POSITIONAL_ID.fullmatch(r.external_id)]
    if positional:
        raise DecisionError(
            "record(s) addressed by their position, give the row an external_id first: " + ", ".join(positional[:10])
        )
    if kind == MERGE and not 2 <= len(refs) <= MAX_MERGE_RECORDS:
        raise DecisionError(f"a merge names 2 to {MAX_MERGE_RECORDS} different records")
    if kind == SPLIT and len(refs) != 2:
        raise DecisionError("a split names exactly 2 different records")
    return refs


async def _known_refs(db: AsyncSession, organization_id: uuid.UUID) -> set[identity.RecordRef]:
    """The records of *organization_id* (since #1543 the asset records, imported on first touch)."""
    from app.models.organization_asset_record import OrganizationAssetRecord
    from app.services.inventory import asset_records as records

    await records.ensure_records(db, organization_id)
    rows = (
        await db.execute(
            select(OrganizationAssetRecord.source, OrganizationAssetRecord.external_id).where(
                OrganizationAssetRecord.organization_id == organization_id
            )
        )
    ).all()
    return {identity.RecordRef(source, external_id) for source, external_id in rows}


async def record_decision(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    kind: str,
    records: Sequence[Mapping[str, Any]],
    reason: str = "",
    author_user_id: uuid.UUID | None = None,
) -> OrganizationAssetDecision:
    """Keep a merge or split and rebuild the store with it (the caller commits and audits).

    Every record must be one the store holds; a merge or split that the stored
    decisions already say is refused as a no-op (``DecisionError``).
    """
    refs = check_decision(kind, records)
    unknown = [r.label() for r in refs if r not in await _known_refs(db, organization_id)]
    if unknown:
        raise DecisionError("unknown record(s): " + ", ".join(unknown[:10]))
    current = await load_decisions(db, organization_id)
    wanted = frozenset(refs)
    if (kind == MERGE and wanted in current.merges) or (kind == SPLIT and wanted in current.splits):
        raise DecisionError(f"this {kind} is already recorded")
    row = OrganizationAssetDecision(
        organization_id=organization_id,
        kind=kind,
        records=[{"source": r.source, "external_id": r.external_id} for r in refs],
        reason=_cut(reason, 500),
        author_user_id=author_user_id,
    )
    db.add(row)
    await db.flush()
    await rebuild_from_profile(db, organization_id)
    return row


async def remove_decision(
    db: AsyncSession, organization_id: uuid.UUID, decision_id: uuid.UUID
) -> OrganizationAssetDecision | None:
    """Drop a merge or split and rebuild the store without it (``None``: not found; the caller commits)."""
    row = (
        await db.execute(
            select(OrganizationAssetDecision).where(
                OrganizationAssetDecision.organization_id == organization_id,
                OrganizationAssetDecision.id == decision_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    await db.delete(row)
    await db.flush()
    await rebuild_from_profile(db, organization_id)
    return row


async def list_decisions(db: AsyncSession, organization_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = (
        (
            await db.execute(
                select(OrganizationAssetDecision)
                .where(OrganizationAssetDecision.organization_id == organization_id)
                .order_by(OrganizationAssetDecision.created_at.desc(), OrganizationAssetDecision.id)
            )
        )
        .scalars()
        .all()
    )
    return [decision_dict(row) for row in rows]


def decision_dict(row: OrganizationAssetDecision) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "records": list(row.records or []),
        "reason": row.reason,
        "author_user_id": str(row.author_user_id) if row.author_user_id else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# ── SBOM import: software of an application or image on an asset ──────

#: The source name SBOM components carry on an asset's software.
SBOM_SOURCE = "sbom"


class SbomImportError(ValueError):
    """An SBOM import the store refuses on an unknown asset (the API answers 404)."""


#: The crypto inventory source of a CycloneDX CBOM imported on an asset (#4073).
CBOM_SOURCE = "cbom"
#: The identifier kinds a CBOM's components are stored on, in order: the one a case and a scan name first.
_CBOM_REF_KINDS: tuple[str, ...] = ("fqdn", "hostname", "ip", "cloud_resource_id")


def cbom_asset_ref(name: object, identifiers: Sequence[Mapping[str, Any]]) -> str:
    """The host key a CBOM imported on an asset is stored on (pure).

    Its records' first FQDN, else host name, address or cloud id, else its name: the
    asset page matches every one of them, a case matches the host it names.
    """
    from app.services.ctem.cases.observed_hosts import host_key

    for kind in _CBOM_REF_KINDS:
        for ids in identifiers:
            value = ids.get(kind) if isinstance(ids, Mapping) else None
            for item in value if isinstance(value, list) else [value]:
                key = host_key(item) if item else ""
                if key:
                    return key
    return host_key(name) if name else ""


async def _import_cbom(db: AsyncSession, organization_id: uuid.UUID, asset_id: uuid.UUID, doc: Any) -> int:
    """Store the ``cryptographic-asset`` components of a CycloneDX document on the asset (#4073).

    They join the crypto inventory as source ``cbom`` on the asset's host key, replacing
    the CBOM components stored on that key before (the last CBOM of an asset wins); the
    other assets' CBOMs are kept. A document with none writes nothing. Answers the count stored.
    """
    from app.services.ctem.surface import crypto_inventory as crypto
    from app.services.ctem.surface.crypto_store import store_inventory

    if not crypto.from_cyclonedx(doc, asset_ref="-"):
        return 0
    name = (
        await db.execute(
            select(OrganizationAsset.name).where(
                OrganizationAsset.organization_id == organization_id, OrganizationAsset.id == asset_id
            )
        )
    ).scalar_one_or_none()
    identifiers = (
        (
            await db.execute(
                select(OrganizationAssetSource.identifiers)
                .where(
                    OrganizationAssetSource.organization_id == organization_id,
                    OrganizationAssetSource.asset_id == asset_id,
                )
                .order_by(OrganizationAssetSource.source, OrganizationAssetSource.external_id)
            )
        )
        .scalars()
        .all()
    )
    ref = cbom_asset_ref(name, [i for i in identifiers if isinstance(i, Mapping)])
    if not ref:
        return 0
    items = crypto.from_cyclonedx(doc, asset_ref=ref, source=CBOM_SOURCE)
    counts = await store_inventory(db, organization_id, CBOM_SOURCE, items, complete=False)
    return counts["components"]


def _manifest_text(value: Any, limit: int = 500) -> str:
    """Paths as stored (#4827, #4872): one per line, whole paths only, under the column's *limit* characters."""
    kept: list[str] = []
    for path in identity.manifest_paths(value):
        if len("\n".join([*kept, path])) > limit:
            break
        kept.append(path)
    return "\n".join(kept)


def sbom_components(sbom: Any) -> list[dict[str, Any]]:
    """The rows an SBOM gives an asset: one per vendor, product and version, bundling component kept.

    A version the SBOM does not give is ``unknown``, never an empty string; a
    component listed twice (same vendor, product and version) is kept once.
    """
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for comp in sbom.components:
        version = comp.version or identity.UNKNOWN_VERSION
        key = (_key(comp.vendor or ""), _key(comp.product), version)
        if key in out:
            continue
        out[key] = {
            "vendor": _cut(comp.vendor, 200),
            "product": _cut(comp.product, 200),
            "version": _cut(version, 100),
            "cpe": _cut(comp.cpe, 300),
            "purl": _cut(comp.purl, 500),
            "bundled_in": _cut(sbom.bundled_in(comp), 300),
            # What the component is (#1495): library, operating_system, ... (the software's type).
            "type": comp.software_type,
            # The components it depends on (#1495), ``product version`` labels.
            "depends_on": [_cut(label, 300) for label in sbom.depends_on(comp)],
        }
    return list(out.values())


def sbom_document_key(doc: Any, file_name: str) -> str:
    """What an SBOM describes, so importing the same document again replaces it.

    CycloneDX: ``metadata.component`` (``name version``); SPDX: ``name``; else the file name.
    """
    if isinstance(doc, Mapping):
        meta = doc.get("metadata")
        main = meta.get("component") if isinstance(meta, Mapping) else None
        if isinstance(main, Mapping) and str(main.get("name") or "").strip():
            return _cut(f"{main.get('name')} {main.get('version') or ''}", 300)
        if doc.get("spdxVersion") and str(doc.get("name") or "").strip():
            return _cut(doc.get("name"), 300)
    return _cut(file_name or "sbom", 300)


#: Software documents an endpoint source writes on its own device records (#1251): ``format`` is the
#: source, so the software ranks by that source's class (``mdm``, ``edr``), not as an SBOM.
ENDPOINT_SOFTWARE_FORMATS: frozenset[str] = frozenset(
    source.key for source in INVENTORY_SOURCES if source.writes_software
)


#: The format of the hand document that carries an administrator's software attachments on an asset (#1495).
HAND_SOFTWARE_FORMAT = "manual"


def _sbom_record(row: OrganizationAssetSbom) -> identity.SourceRecord:
    source = row.format if row.format in ENDPOINT_SOFTWARE_FORMATS | {HAND_SOFTWARE_FORMAT} else SBOM_SOURCE
    return identity.SourceRecord(
        source=source,
        external_id=f"{row.anchor_source}:{row.anchor_external_id}:{row.document_key}",
        software=[
            {**c, "first_seen": row.imported_at, "last_seen": row.imported_at}
            for c in row.components or []
            if isinstance(c, Mapping)
        ],
        last_seen=row.imported_at,
    )


async def load_sboms(
    db: AsyncSession, organization_id: uuid.UUID
) -> dict[identity.RecordRef, list[identity.SourceRecord]]:
    """The SBOMs of *organization_id*, by the source record they are anchored on, as ``sbom`` records."""
    rows = (
        (
            await db.execute(
                select(OrganizationAssetSbom)
                .where(OrganizationAssetSbom.organization_id == organization_id)
                .order_by(OrganizationAssetSbom.imported_at, OrganizationAssetSbom.id)
            )
        )
        .scalars()
        .all()
    )
    out: dict[identity.RecordRef, list[identity.SourceRecord]] = {}
    for row in rows:
        out.setdefault(identity.RecordRef(row.anchor_source, row.anchor_external_id), []).append(_sbom_record(row))
    return out


async def replace_endpoint_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    source: str,
    software: Mapping[str, list[dict[str, Any]]],
    *,
    complete: bool,
    unread: Collection[str] = (),
) -> int:
    """Store the software an endpoint source read per device, anchored on its device record (#1251).

    One document per device (``document_key`` the source): a re-run replaces its
    components, so versions follow the source. When the read was *complete*, the
    documents of devices it no longer returned are removed with them, except the
    *unread* devices (their software read failed): their stored document is kept.
    Answers the number of documents written or removed; the caller rebuilds the store.
    """
    if source not in ENDPOINT_SOFTWARE_FORMATS:
        raise ValueError(f"source must be one of {', '.join(sorted(ENDPOINT_SOFTWARE_FORMATS))}")
    stored = {
        row.anchor_external_id: row
        for row in (
            await db.execute(
                select(OrganizationAssetSbom).where(
                    OrganizationAssetSbom.organization_id == organization_id,
                    OrganizationAssetSbom.anchor_source == source,
                    OrganizationAssetSbom.document_key == source,
                )
            )
        )
        .scalars()
        .all()
    }
    changed = 0
    now = datetime.now(UTC)
    for external_id, entries in software.items():
        external_id = _cut(external_id, 200)
        components = [
            {
                "vendor": _cut(e.get("vendor"), 200),
                "product": _cut(e.get("product"), 300),
                "version": _cut(e.get("version"), 100) or identity.UNKNOWN_VERSION,
                "cpe": _cut(e.get("cpe"), 500),
                "purl": _cut(e.get("purl"), 500),
                "bundled_in": "",
                # The manifest or lockfile a code source names for this version (#4827).
                **({"manifest_path": _manifest_text(e.get("manifest_path"))} if e.get("manifest_path") else {}),
                # The strings the source reported before they were made readable (#4148).
                **{k: _cut(e.get(k), 300) for k in ("raw_vendor", "raw_product") if e.get(k)},
            }
            for e in entries
            if isinstance(e, Mapping) and str(e.get("product") or "").strip()
        ]
        row = stored.pop(external_id, None)
        if row is None:
            row = OrganizationAssetSbom(
                organization_id=organization_id,
                anchor_source=source,
                anchor_external_id=external_id,
                document_key=source,
                format=source,
                file_name="",
            )
            db.add(row)
        elif row.components == components:
            continue
        row.components = components
        row.imported_at = now
        changed += 1
    if complete:
        keep = {_cut(external_id, 200) for external_id in unread}
        for external_id, row in stored.items():
            if external_id in keep:
                continue
            await db.delete(row)
            changed += 1
    await db.flush()
    return changed


async def import_sbom(
    db: AsyncSession,
    organization_id: uuid.UUID,
    asset_id: uuid.UUID,
    *,
    data: bytes,
    file_name: str = "",
    author_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Import an SBOM on an asset and rebuild the store (the caller commits and audits).

    The document is anchored on the asset's first source record, so it follows
    the asset through every rebuild and merge. The same document imported again
    replaces its components (idempotent); components another document gave are
    kept. ``SbomImportError`` names an unknown asset; ``sbom_parser.SbomError``
    a document refused.
    """
    import json

    from app.services import sbom_parser

    anchor = (
        await db.execute(
            select(OrganizationAssetSource.source, OrganizationAssetSource.external_id)
            .join(OrganizationAsset, OrganizationAsset.id == OrganizationAssetSource.asset_id)
            .where(OrganizationAsset.organization_id == organization_id, OrganizationAsset.id == asset_id)
            .order_by(OrganizationAssetSource.source, OrganizationAssetSource.external_id)
            .limit(1)
        )
    ).first()
    if anchor is None:
        raise SbomImportError("Asset not found")
    sbom = sbom_parser.parse_bytes(data)
    components = sbom_components(sbom)
    doc = json.loads(data)
    document_key = sbom_document_key(doc, file_name)
    source, external_id = str(anchor[0]), str(anchor[1])
    row = (
        await db.execute(
            select(OrganizationAssetSbom).where(
                OrganizationAssetSbom.organization_id == organization_id,
                OrganizationAssetSbom.anchor_source == source,
                OrganizationAssetSbom.anchor_external_id == external_id,
                OrganizationAssetSbom.document_key == document_key,
            )
        )
    ).scalar_one_or_none()
    replaced = row is not None
    if row is None:
        row = OrganizationAssetSbom(
            organization_id=organization_id,
            anchor_source=source,
            anchor_external_id=external_id,
            document_key=document_key,
        )
        db.add(row)
    row.format = sbom.format
    row.file_name = _cut(file_name, 300)
    row.components = components
    row.author_user_id = author_user_id
    row.imported_at = datetime.now(UTC)
    await db.flush()
    crypto = await _import_cbom(db, organization_id, asset_id, doc) if sbom.format == "cyclonedx" else 0
    await rebuild_from_profile(db, organization_id)
    return {
        "id": str(row.id),
        "format": sbom.format,
        "document": document_key,
        "components": len(components),
        "crypto_components": crypto,
        "unknown_versions": sum(1 for c in components if c["version"] == identity.UNKNOWN_VERSION),
        "bundled": sum(1 for c in components if c["bundled_in"]),
        "replaced": replaced,
    }


def _jsonable(value: Any) -> Any:
    """*value* with datetimes as ISO strings, for a JSONB column."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


async def ensure_built(db: AsyncSession, organization_id: uuid.UUID | None = None) -> uuid.UUID | None:
    """Make sure the store is built from the asset records; answer the organization id (``None``: no profile).

    Since #1543 the records (``organization_asset_records``) are the source of
    truth and every row write refreshes its identity clusters itself: the first
    call for an organization imports its profile rows and builds the store
    once, later calls cost a few indexed probes.

    A store an older release built (:func:`needs_upgrade_rebuild`) is rebuilt in the
    background (:func:`schedule_upgrade_rebuild`), never in the caller's transaction
    (#4138): a read answers what the store holds at once instead of waiting on the
    organization lock behind a rebuild of the whole organization, and a read that
    never commits can no longer roll the rebuild back and start it again.
    """
    from app.services.inventory import asset_records as records

    org = await records.ensure_records(db, organization_id)
    if org is None or _probed_clean(org):
        return org
    if await needs_upgrade_rebuild(db, org):
        schedule_upgrade_rebuild(org)
    else:
        _mark_clean(org)
    return org


#: When this process last found each organization's store clean (``time.monotonic``), #4162.
_CLEAN_SINCE: dict[uuid.UUID, float] = {}
#: How long a clean answer of :func:`needs_upgrade_rebuild` is trusted before the probes run again (#4162).
#: The probes scan every installation and software of the organization (regular expressions no index
#: serves), so a read never pays them more than once per window and per process.
CLEAN_PROBE_SECONDS = 600.0


def _probed_clean(organization_id: uuid.UUID) -> bool:
    """Whether this process found *organization_id*'s store clean less than :data:`CLEAN_PROBE_SECONDS` ago."""
    since = _CLEAN_SINCE.get(organization_id)
    return since is not None and time.monotonic() - since < CLEAN_PROBE_SECONDS


def _mark_clean(organization_id: uuid.UUID) -> None:
    _CLEAN_SINCE[organization_id] = time.monotonic()


async def needs_upgrade_rebuild(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether the store of *organization_id* was built by an older release and needs one rebuild.

    A store built before software was an entity (#1495), before a language package was keyed by
    its ecosystem (#3910), before publishers were folded (#4119), before a Store app's
    certificate publisher was read (#4148), or before a trailing ``version <x.y.z>`` left the
    product name (#5870): one rebuild links it, splits the mixed records, renames the
    installations and merges the twins of one product. Assets sharing a serial, a device id or a MAC
    address that no possible match names (#6616) are named by it too, and a website merged with a device on a
    short host name leaves it (#7272). The all-zero device id stops being a key,
    the records an EDR listed in turn become one asset (#6627), and a device id that is only a record's own id
    stops being one (#7442). A few bounded probes.
    """
    from app.services.inventory import software_store

    return (
        await _unlinked_installation(db, organization_id)
        or await software_store.has_legacy_package_record(db, organization_id)
        or await software_store.has_unfolded_publisher_record(db, organization_id)
        or await software_store.has_certificate_publisher_record(db, organization_id)
        or await software_store.has_version_suffix_record(db, organization_id)
        or await has_conflicting_hostname_merge(db, organization_id)
        or await has_legacy_owner_field(db, organization_id)
        or await has_null_device_id(db, organization_id)
        or await has_own_id_as_device_id(db, organization_id)
        or await has_unnamed_same_machine(db, organization_id)
        or await has_unjoined_chain(db, organization_id)
    )


async def has_null_device_id(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether a record is still keyed on the all-zero device id (#6627); the rebuild drops those keys, so once."""
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident

    return (
        await db.scalar(
            select(Ident.id)
            .where(
                Ident.organization_id == organization_id,
                Ident.kind == "device_id",
                Ident.value.in_(identity.NO_DEVICE_IDS),
            )
            .limit(1)
        )
    ) is not None


async def has_own_id_as_device_id(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether a record is still keyed on a device id that is only the own id of a record (#7442).

    The rebuild stores each of those keys under its own kind (``asset_records._settle_own_ids``), whatever it then
    joins or keeps apart, so it is asked for once. Two reads compared in memory: a join on the lower-cased id has no
    index to serve it.
    """
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.asset_owners import HAND_SOURCES

    keys = await db.execute(
        select(Ident.value).where(Ident.organization_id == organization_id, Ident.kind == "device_id").distinct()
    )
    device_ids = set(keys.scalars())
    if not device_ids:
        return False
    ids = await db.execute(
        select(Rec.external_id).where(Rec.organization_id == organization_id, Rec.source.not_in(HAND_SOURCES))
    )
    return any(identity.normalize_identifier("device_id", external_id) in device_ids for external_id in ids.scalars())


def _stored_source(
    source: str, external_id: str, identifiers: Any, first_seen: Any, last_seen: datetime | None, category: str | None
) -> identity.SourceRecord:
    """A stored source record as the identity engine compares it: its keys, its dates and its own category (#7272)."""
    return identity.SourceRecord(
        source=source,
        external_id=external_id,
        identifiers=dict(identifiers or {}),
        fields={"category": category},
        last_seen=last_seen,
        first_seen=identity._row_last_seen(first_seen),
    )


async def has_unjoined_chain(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether records an EDR listed in turn under one device id still sit on several assets (#6627).

    A write matches its own records again, so this is for a store another release wrote. One query names the
    device ids an EDR holds on more than one asset with a first-seen date; their records are matched again in
    memory, so the ids today's rules keep apart (two live clones, a split) never ask for a rebuild.
    """
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.domain_settings import stored_profile

    version = await _current(db, organization_id)
    key_order, _precedence = identity_settings(await stored_profile(db, version))
    order = tuple(key_order or identity.DEFAULT_KEY_ORDER)
    if "device_id" not in order:
        return False
    values = list(
        (
            await db.execute(
                select(Ident.value)
                .join(Rec, Rec.id == Ident.record_id)
                .where(
                    Ident.organization_id == organization_id,
                    Ident.kind == "device_id",
                    Rec.source.in_(identity.EDR_SOURCES),
                    Rec.fields["first_seen"].astext != "",
                )
                .group_by(Ident.value, Rec.source)
                .having(func.count(Rec.asset_id.distinct()) > 1)
                .distinct()
            )
        ).scalars()
    )
    if not values:
        return False
    held: set[uuid.UUID] = set()
    for start in range(0, len(values), WRITE_CHUNK):
        found_ids = await db.execute(
            select(Rec.asset_id)
            .join(Ident, Ident.record_id == Rec.id)
            .where(
                Ident.organization_id == organization_id,
                Ident.kind == "device_id",
                Ident.value.in_(values[start : start + WRITE_CHUNK]),
                Rec.asset_id.is_not(None),
            )
            .distinct()
        )
        held |= {asset_id for asset_id in found_ids.scalars() if asset_id is not None}
    asset_of: dict[identity.RecordRef, uuid.UUID] = {}
    records: list[identity.SourceRecord] = []
    ordered = sorted(held)
    for start in range(0, len(ordered), WRITE_CHUNK):
        rows = await db.execute(
            select(
                OrganizationAssetSource.asset_id,
                OrganizationAssetSource.source,
                OrganizationAssetSource.external_id,
                OrganizationAssetSource.identifiers,
                OrganizationAssetSource.fields["first_seen"].astext,
                OrganizationAssetSource.last_seen_at,
                OrganizationAssetSource.fields["category"].astext,
            ).where(OrganizationAssetSource.asset_id.in_(ordered[start : start + WRITE_CHUNK]))
        )
        for asset_id, *stored in rows.all():
            record = _stored_source(*stored)
            records.append(record)
            asset_of[record.ref] = asset_id
    decisions = await load_decisions(db, organization_id)
    things = await asyncio.to_thread(identity.match_records, records, key_order=order, decisions=decisions)
    wanted = set(values)
    for thing in things:
        assets: dict[tuple[str, str], set[uuid.UUID]] = {}
        for record in thing.records:
            if identity.is_edr(record.source):
                for value in record.keys("device_id") & wanted:
                    assets.setdefault((record.source, value), set()).add(asset_of[record.ref])
        if any(len(found) > 1 for found in assets.values()):
            return True
    return False


async def has_legacy_owner_field(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether an asset still holds the retired ``owner`` field (#5583): a release before it wrote it after the migration.

    One rebuild merges the records again into ``asset_owner`` and ``device_user`` (the records upgrade
    their own ``owner`` as they are read, :func:`profile.upgrade_legacy_owner`).
    """
    return (
        await db.scalar(
            select(OrganizationAsset.id)
            .where(OrganizationAsset.organization_id == organization_id, OrganizationAsset.fields.has_key("owner"))
            .limit(1)
        )
    ) is not None


async def has_conflicting_hostname_merge(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether an asset merged on a hostname holds records today's rules keep apart (#4627).

    Before #4627 a source that wrote its FQDN only in the hostname field never had it compared,
    so two machines sharing a first label (``worker-017.apac-au...``, ``worker-017.staging...``)
    were stored as one asset. Before #7272 a website joined any device named like its first label.
    Only the assets merged on a hostname are read: one query for them, one for their records'
    identifiers and categories; the rematch itself is in memory.
    """
    merged = [
        a
        for (a,) in (
            await db.execute(
                select(OrganizationAsset.id).where(
                    OrganizationAsset.organization_id == organization_id,
                    OrganizationAsset.merged_on.contains([{"kind": "hostname"}]),
                )
            )
        ).all()
    ]
    if not merged:
        return False
    by_asset: dict[uuid.UUID, list[identity.SourceRecord]] = {}
    for asset_id, *stored in (
        await db.execute(
            select(
                OrganizationAssetSource.asset_id,
                OrganizationAssetSource.source,
                OrganizationAssetSource.external_id,
                OrganizationAssetSource.identifiers,
                # #6627: a replacement chain is told by its dates; without them it would read as a wrong merge.
                OrganizationAssetSource.fields["first_seen"].astext,
                OrganizationAssetSource.last_seen_at,
                OrganizationAssetSource.fields["category"].astext,
            ).where(
                OrganizationAssetSource.organization_id == organization_id, OrganizationAssetSource.asset_id.in_(merged)
            )
        )
    ).all():
        by_asset.setdefault(asset_id, []).append(_stored_source(*stored))
    from app.services.domain_settings import stored_profile

    version = await _current(db, organization_id)
    key_order, _precedence = identity_settings(await stored_profile(db, version))
    decisions = await load_decisions(db, organization_id)
    order = tuple(key_order or identity.DEFAULT_KEY_ORDER)
    return any(
        identity.splits_on_rematch(records, key_order=order, decisions=decisions) for records in by_asset.values()
    )


async def has_unnamed_same_machine(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether assets share a serial, a device id or a MAC address that none names as a possible match (#6616).

    Before #6616 a match refused because one source lists both ids was dropped, and a sync that changes no
    record never matches it again. One query names the shared values no holder's ``possible_matches``
    carries; on a store today's rules built only the pairs an administrator split are left. Those are matched
    again in memory, so a value today's rules keep silent never asks for a rebuild.
    """
    from app.models.organization_asset_record import OrganizationAssetIdentifier as Ident
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.domain_settings import stored_profile

    version = await _current(db, organization_id)
    key_order, _precedence = identity_settings(await stored_profile(db, version))
    order = tuple(key_order or identity.DEFAULT_KEY_ORDER)
    named = OrganizationAsset.possible_matches.contains(
        func.jsonb_build_array(func.jsonb_build_object("kind", Ident.kind, "value", Ident.value))
    )
    unnamed = (
        await db.execute(
            select(Ident.kind, Ident.value, func.array_agg(OrganizationAsset.id.distinct()))
            .join(Rec, Rec.id == Ident.record_id)
            .join(OrganizationAsset, OrganizationAsset.id == Rec.asset_id)
            .where(
                Ident.organization_id == organization_id,
                Ident.kind.in_([k for k in identity.MACHINE_KINDS if k in order]),
                Ident.value.not_in(identity.NO_DEVICE_IDS),
            )
            .group_by(Ident.kind, Ident.value)
            .having(func.count(OrganizationAsset.id.distinct()) > 1, func.bool_or(named).is_(False))
        )
    ).all()
    if not unnamed:
        return False
    held = sorted({asset_id for _k, _v, ids in unnamed for asset_id in ids})
    records: list[identity.SourceRecord] = []
    for start in range(0, len(held), WRITE_CHUNK):
        rows = await db.execute(
            select(
                OrganizationAssetSource.source,
                OrganizationAssetSource.external_id,
                OrganizationAssetSource.identifiers,
                OrganizationAssetSource.fields["first_seen"].astext,
                OrganizationAssetSource.last_seen_at,
                OrganizationAssetSource.fields["category"].astext,
            ).where(OrganizationAssetSource.asset_id.in_(held[start : start + WRITE_CHUNK]))
        )
        stored: Sequence[Any] = rows.all()
        records += [
            _stored_source(s, e, identity.with_hostname_fqdns(ids or {}), first, last, category)
            for s, e, ids, first, last, category in stored
        ]
    decisions = await load_decisions(db, organization_id)
    things = await asyncio.to_thread(identity.match_records, records, key_order=order, decisions=decisions)
    wanted = {(kind, value) for kind, value, _ids in unnamed}
    return any((h["kind"], h["value"]) in wanted for thing in things for h in thing.possible_matches)


async def rebuild_if_needed(db: AsyncSession, organization_id: uuid.UUID, *, wait: bool = True) -> bool:
    """Run the upgrade rebuild of *organization_id* in *db* when one is needed; answer whether it ran.

    Takes the organization lock first: with *wait* false, a lock another writer holds answers
    ``False`` at once (that writer, or the next call, does it). The probes are read again under
    the lock, so two callers never rebuild twice. The caller commits.
    """
    from app.services.inventory import asset_records as records

    if wait:
        await records.lock_organization(db, organization_id)
    elif not await records.try_lock_organization(db, organization_id):
        return False
    if not await needs_upgrade_rebuild(db, organization_id):
        return False
    await records.rebuild_from_records(db, organization_id, locked=True)
    return True


#: Organizations whose upgrade rebuild runs in this process (one task each).
_UPGRADE_REBUILDS: dict[uuid.UUID, asyncio.Task[None]] = {}
#: The statement timeout of the background rebuild's transaction: the web pool's 30 s is a read's
#: budget, not a rebuild's (#4138).
_UPGRADE_REBUILD_TIMEOUT_SQL = "SET LOCAL statement_timeout = '600s'"
#: The longest a background rebuild runs before it is cancelled and rolled back (the next read retries).
UPGRADE_REBUILD_SECONDS = 3600


def schedule_upgrade_rebuild(organization_id: uuid.UUID) -> asyncio.Task[None] | None:
    """Start the upgrade rebuild of *organization_id* in the background, once per process (#4138).

    The task opens its own session, takes the organization lock without waiting, rebuilds
    under a statement timeout of its own and commits, so the reads that scheduled it never
    wait for it and never roll it back. Answers the task (``None`` without a running loop).
    """
    running = _UPGRADE_REBUILDS.get(organization_id)
    if running is not None and not running.done():
        return running
    try:
        task = asyncio.get_running_loop().create_task(
            _upgrade_rebuild(organization_id), name=f"asset-store-upgrade-rebuild:{organization_id}"
        )
    except RuntimeError:
        return None
    _UPGRADE_REBUILDS[organization_id] = task
    task.add_done_callback(lambda done: _forget_upgrade_rebuild(organization_id, done))
    return task


def _forget_upgrade_rebuild(organization_id: uuid.UUID, done: asyncio.Task[None]) -> None:
    if _UPGRADE_REBUILDS.get(organization_id) is done:
        del _UPGRADE_REBUILDS[organization_id]


async def _upgrade_rebuild(organization_id: uuid.UUID) -> None:
    from sqlalchemy import text

    from app.core.database import async_session

    try:
        async with asyncio.timeout(UPGRADE_REBUILD_SECONDS), async_session() as db:
            await db.execute(text(_UPGRADE_REBUILD_TIMEOUT_SQL))
            if await rebuild_if_needed(db, organization_id, wait=False):
                await db.commit()
                _mark_clean(organization_id)
                logger.info("Asset store of %s rebuilt after an upgrade", organization_id)
            else:
                await db.rollback()
    except Exception:
        logger.warning(
            "Asset store upgrade rebuild of %s failed; the next read retries", organization_id, exc_info=True
        )


async def _unlinked_installation(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether an installation of *organization_id* names no software version yet (one indexed probe)."""
    found = await db.execute(
        select(OrganizationAssetSoftware.id)
        .where(
            OrganizationAssetSoftware.organization_id == organization_id,
            OrganizationAssetSoftware.software_version_id.is_(None),
        )
        .limit(1)
    )
    return found.first() is not None


@dataclass
class Page:
    items: list[dict[str, Any]]
    total: int
    offset: int
    limit: int


def _limit(limit: int) -> int:
    return max(1, min(int(limit or 50), MAX_PAGE))


async def _attach_record_ids(
    db: AsyncSession,
    organization_id: uuid.UUID,
    asset_ids: Sequence[uuid.UUID],
    refs: Mapping[uuid.UUID, list[dict[str, str]]],
) -> None:
    """Add ``id`` (the asset record a row API writes, #1543) to each ``(source, external_id)`` ref of *refs*."""
    from app.models.organization_asset_record import OrganizationAssetRecord

    rec = OrganizationAssetRecord
    found = {
        (asset_id, source, external_id): str(record_id)
        for record_id, asset_id, source, external_id in (
            await db.execute(
                select(rec.id, rec.asset_id, rec.source, rec.external_id).where(
                    rec.organization_id == organization_id, rec.asset_id.in_(list(asset_ids))
                )
            )
        ).all()
    }
    for asset_id, items in refs.items():
        for ref in items:
            record_id = found.get((asset_id, ref["source"], ref["external_id"]))
            if record_id:
                ref["id"] = record_id


def _summary(
    asset: OrganizationAsset,
    sources: list[str],
    software_count: int,
    records: list[dict[str, str]] | None = None,
    seen: Iterable[tuple[Any, Any]] = (),
) -> dict[str, Any]:
    fields = asset.fields or {}
    first_seen, last_seen = identity.seen_span(seen)

    def value(name: str) -> Any:
        entry = fields.get(name)
        return entry.get("value") if isinstance(entry, Mapping) else None

    return {
        "id": str(asset.id),
        "name": asset.name,
        "category": value("category"),
        "subcategory": value("subcategory"),
        "criticality": value("criticality"),
        "internet_facing": value("internet_facing"),
        # The asset owner and the device user (#5583): informational, never the CTEM owner routing reads.
        "asset_owner": value("asset_owner"),
        "device_user": value("device_user"),
        "os_family": value("os_family"),
        "os_version": value("os_version"),
        "sources": sources,
        "software_count": software_count,
        # The earliest first seen and the latest last seen its sources give (#7460), None when none does.
        "first_seen": first_seen.isoformat() if first_seen else None,
        "last_seen": last_seen.isoformat() if last_seen else None,
        "merged_on": asset.merged_on or [],
        # The source records merged into it, by address: what a merge of assets names (#1178).
        "records": records or [],
    }


#: The asset fields the list filters on (``fields.<name>.value``), in the order the facets answer them.
#: The asset owner and the device user (#5583 UX r2 B3) are facets too, so the list filters on who is accountable.
FILTER_FIELDS: tuple[str, ...] = (
    "category",
    "subcategory",
    "criticality",
    "internet_facing",
    "asset_owner",
    "device_user",
)
#: Fields a list filters on with no facet in the sidebar: the agent read of the inventory (#1774).
LIST_ONLY_FILTER_FIELDS: tuple[str, ...] = ("os_family", "status")
#: The fields a free-text search reads besides the name (#2085): an OS family or a build number finds its hosts.
TEXT_FIELDS: tuple[str, ...] = ("os_family", "os_version", "asset_owner", "device_user")
#: The most values :func:`held_values` names per field.
MAX_HELD_VALUES = 20


def _field_value(name: str) -> Any:
    return OrganizationAsset.fields[name]["value"].astext


#: The shortest id prefix a read takes for an id (#2103): eight hex characters, as ids are quoted.
MIN_ID_PREFIX = 8


def id_prefix(value: str) -> str | None:
    """*value* as a UUID prefix (hex and dashes, 8+ hex characters, lower case), else ``None``."""
    text = str(value or "").strip().lower()
    if len(text.replace("-", "")) < MIN_ID_PREFIX or any(c not in "0123456789abcdef-" for c in text):
        return None
    return text


def _text(value: str) -> str:
    """*value* as a free-text search compares it: whitespace collapsed, lower case (PostgreSQL ``lower``)."""
    return " ".join(str(value or "").split()).lower()


def _group_ids(values: Sequence[str]) -> list[uuid.UUID]:
    """The asset group ids among *values*; a value that is not a UUID names no group."""
    out: list[uuid.UUID] = []
    for value in values:
        try:
            out.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return out


def assets_in_groups(organization_id: uuid.UUID, group_ids: Sequence[uuid.UUID]) -> Any:
    """The canonical assets one of whose records is a member of one of *group_ids* (#1556), as a subquery.

    Also the asset set of the asset group page's findings (#5204), joined on ``exposure_findings.asset_id``.
    """
    return (
        select(OrganizationAssetRecord.asset_id)
        .join(OrganizationAssetGroupMember, OrganizationAssetGroupMember.record_id == OrganizationAssetRecord.id)
        .where(
            OrganizationAssetRecord.organization_id == organization_id,
            OrganizationAssetRecord.asset_id.is_not(None),
            OrganizationAssetGroupMember.group_id.in_(list(group_ids)),
        )
    )


class UnknownInventoryIdError(LookupError):
    """An asset or asset group id the inventory does not hold; the message is the reader's."""


async def assets_by_id(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    asset_id: uuid.UUID | None = None,
    group_id: uuid.UUID | None = None,
) -> tuple[tuple[str, str], ...]:
    """The ``(id, name)`` of one inventory asset (#6688), or of each of an asset group (#5204).

    The one lookup of the case lists, REST and agent (#6873); :class:`UnknownInventoryIdError` when unknown.
    """
    query = select(OrganizationAsset.id, OrganizationAsset.name).where(
        OrganizationAsset.organization_id == organization_id
    )
    if group_id is not None:
        group = select(OrganizationAssetGroup.id).where(
            OrganizationAssetGroup.organization_id == organization_id, OrganizationAssetGroup.id == group_id
        )
        if (await db.execute(group)).scalar() is None:
            raise UnknownInventoryIdError("No asset group with this id")
        query = query.where(OrganizationAsset.id.in_(assets_in_groups(organization_id, [group_id])))
    if asset_id is not None:
        query = query.where(OrganizationAsset.id == asset_id)
    found = tuple(sorted((str(i), str(name or "")) for i, name in (await db.execute(query)).all()))
    if asset_id is not None and not found:
        raise UnknownInventoryIdError("No asset with this id")
    return found


async def holds_name(db: AsyncSession, organization_id: uuid.UUID, name: str) -> bool:
    """Whether an inventory asset has exactly this name (case and spaces folded)."""
    query = select(OrganizationAsset.id).where(
        OrganizationAsset.organization_id == organization_id, OrganizationAsset.name_key == _key(name)[:300]
    )
    return (await db.execute(query.limit(1))).first() is not None


#: The filter that keeps the stale assets, or with ``false`` the others (#7459).
STALE = "stale"


def _stale_assets(organization_id: uuid.UUID, since: datetime) -> Any:
    """The assets whose newest last seen date is before *since*, as a subquery; one with no date is not stale."""
    src = OrganizationAssetSource
    return (
        select(src.asset_id)
        .where(src.organization_id == organization_id)
        .group_by(src.asset_id)
        .having(func.max(src.last_seen_at) < since)
    )


def _asset_where(
    organization_id: uuid.UUID,
    *,
    q: str = "",
    filters: Mapping[str, Sequence[str]] | None = None,
    skip: str | None = None,
    stale_since: datetime | None = None,
) -> list[Any]:
    """The clauses of the asset list: a text, then each filter but *skip* (OR within, AND across).

    The text is a case-insensitive substring of the name or of one of :data:`TEXT_FIELDS`, or the
    start of the asset id (a case's ``running_versions`` names assets by id, #2103); a field
    filter compares case-insensitively, so ``os_family:windows`` keeps the ``Windows`` hosts (#2085).
    """
    where: list[Any] = [OrganizationAsset.organization_id == organization_id]
    if q.strip():
        text = _text(q)
        prefix = id_prefix(q)
        where.append(
            or_(
                OrganizationAsset.name_key.contains(_key(q)),
                *(func.lower(_field_value(name)).contains(text, autoescape=True) for name in TEXT_FIELDS),
                *((cast(OrganizationAsset.id, String).like(f"{prefix}%"),) if prefix else ()),
            )
        )
    for name, values in (filters or {}).items():
        wanted = [str(v) for v in values if str(v).strip()]
        if not wanted or name == skip:
            continue
        if name == STALE:
            asked = {v.strip().lower() == "true" for v in wanted}
            if stale_since is not None and len(asked) == 1:
                stale = OrganizationAsset.id.in_(_stale_assets(organization_id, stale_since))
                where.append(stale if asked == {True} else ~stale)
        elif name == "group":
            # A group filter of ids none of which parses keeps no asset, never every asset.
            where.append(OrganizationAsset.id.in_(assets_in_groups(organization_id, _group_ids(wanted))))
        elif name == "source":
            where.append(
                OrganizationAsset.id.in_(
                    select(OrganizationAssetSource.asset_id).where(
                        OrganizationAssetSource.organization_id == organization_id,
                        OrganizationAssetSource.source.in_(wanted),
                    )
                )
            )
        elif name in FILTER_FIELDS or name in LIST_ONLY_FILTER_FIELDS:
            where.append(func.lower(_field_value(name)).in_(sorted({v.strip().lower() for v in wanted})))
    return where


async def held_values(
    db: AsyncSession,
    organization_id: uuid.UUID,
    filters: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, list[str]]:
    """The values each field filter of *filters* holds across the organization's assets (#2085).

    What a read that kept no row names, so a zero is never silent: ``{"os_family": ["Linux", "Windows"]}``.
    Only the ``fields`` filters are answered (never ``source`` or ``group``), at most
    :data:`MAX_HELD_VALUES` values each, sorted.
    """
    out: dict[str, list[str]] = {}
    for name, values in (filters or {}).items():
        if not any(str(v).strip() for v in values):
            continue
        if name not in FILTER_FIELDS and name not in LIST_ONLY_FILTER_FIELDS:
            continue
        column = _field_value(name)
        rows = (
            await db.execute(
                select(column)
                .where(OrganizationAsset.organization_id == organization_id, column.is_not(None), column != "")
                .group_by(column)
                .order_by(column)
                .limit(MAX_HELD_VALUES)
            )
        ).scalars()
        out[name] = [str(value) for value in rows]
    return out


async def asset_facets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    q: str = "",
    filters: Mapping[str, Sequence[str]] | None = None,
    stale_since: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Each filter's values with their asset count, for the faceted sidebar of the asset list (#1501).

    A facet's counts apply the search and every OTHER facet's picked values, so a count says how many
    assets picking that value would add (OR within a facet, AND across). A subcategory names its category.
    """
    facets: dict[str, list[dict[str, Any]]] = {}
    for name in FILTER_FIELDS:
        column = _field_value(name)
        kept_by = _asset_where(organization_id, q=q, filters=filters, skip=name, stale_since=stale_since)
        where = [*kept_by, column.is_not(None), column != ""]
        if name == "subcategory":
            parent = _field_value("category")
            rows = (
                await db.execute(
                    select(parent, column, func.count())
                    .select_from(OrganizationAsset)
                    .where(*where)
                    .group_by(parent, column)
                    .order_by(parent, column)
                    .limit(MAX_PAGE)
                )
            ).all()
            facets[name] = [
                {"value": str(value), "count": int(count), "category": str(category or "")}
                for category, value, count in rows
            ]
            continue
        rows = (
            await db.execute(
                select(column, func.count())
                .select_from(OrganizationAsset)
                .where(*where)
                .group_by(column)
                .order_by(column)
                .limit(MAX_PAGE)
            )
        ).all()
        facets[name] = [{"value": str(value), "count": int(count)} for value, count in rows]
    if stale_since is not None:
        kept_by = _asset_where(
            organization_id, q=q, filters={**(filters or {}), STALE: ["true"]}, stale_since=stale_since
        )
        stale = (await db.execute(select(func.count()).select_from(OrganizationAsset).where(*kept_by))).scalar() or 0
        facets[STALE] = [{"value": "true", "count": int(stale)}] if stale else []
    kept = select(OrganizationAsset.id).where(
        *_asset_where(organization_id, q=q, filters=filters, skip="source", stale_since=stale_since)
    )
    sources = (
        await db.execute(
            select(OrganizationAssetSource.source, func.count(func.distinct(OrganizationAssetSource.asset_id)))
            .where(
                OrganizationAssetSource.organization_id == organization_id,
                OrganizationAssetSource.asset_id.in_(kept),
            )
            .group_by(OrganizationAssetSource.source)
            .order_by(OrganizationAssetSource.source)
            .limit(MAX_PAGE)
        )
    ).all()
    facets["source"] = [{"value": str(value), "count": int(count)} for value, count in sources]
    # The asset groups (#1556): each group's id as the value, its name as the label, its kept assets counted once.
    kept = select(OrganizationAsset.id).where(
        *_asset_where(organization_id, q=q, filters=filters, skip="group", stale_since=stale_since)
    )
    rec, member, grp = OrganizationAssetRecord, OrganizationAssetGroupMember, OrganizationAssetGroup
    groups = (
        await db.execute(
            select(grp.id, grp.name, func.count(func.distinct(rec.asset_id)))
            .join(member, member.group_id == grp.id)
            .join(rec, rec.id == member.record_id)
            .where(grp.organization_id == organization_id, rec.asset_id.in_(kept))
            .group_by(grp.id, grp.name, grp.name_key)
            .order_by(grp.name_key, grp.id)
            .limit(MAX_PAGE)
        )
    ).all()
    facets["group"] = [{"value": str(gid), "count": int(count), "label": str(name)} for gid, name, count in groups]
    return facets


#: What the asset list sorts on (#7460); a value outside it is refused by the API.
ASSET_SORTS: tuple[str, ...] = ("name", "first_seen", "last_seen")


def _asset_order(sort: str, descending: bool) -> list[Any]:
    """The ORDER BY of the asset list; the merged dates are those of :func:`identity.seen_span`, no date last."""
    ties = [OrganizationAsset.name_key, OrganizationAsset.canonical_key]
    if sort not in ("first_seen", "last_seen"):
        return [t.desc() for t in ties] if descending else ties
    src = aliased(OrganizationAssetSource)
    if sort == "last_seen":
        merged: Any = func.max(src.last_seen_at)
    else:
        # Kept as the text the source sent: one PostgreSQL cannot read counts as no date, never as an error.
        text = src.fields["first_seen"].astext
        readable = and_(text.op("~")(r"^\d{4}-\d{2}-\d{2}"), func.pg_input_is_valid(text, "timestamptz"))
        merged = func.min(case((readable, cast(text, DateTime(timezone=True)))))
    date = select(merged).where(src.asset_id == OrganizationAsset.id).correlate(OrganizationAsset).scalar_subquery()
    return [(date.desc() if descending else date.asc()).nulls_last(), *ties]


async def list_assets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    q: str = "",
    offset: int = 0,
    limit: int = 50,
    filters: Mapping[str, Sequence[str]] | None = None,
    sort: str = "name",
    descending: bool = False,
    stale_since: datetime | None = None,
) -> Page:
    """The canonical assets of *organization_id*, by *sort* (:data:`ASSET_SORTS`), filtered on a text *q*.

    *q* is searched in the name, the OS and the owner. With *stale_since*, each item says whether no source has
    seen it since (``stale``), and *filters* takes it.

    *filters* keeps the assets whose field (``FILTER_FIELDS``) holds one of the
    values given, and with ``source`` the assets one of whose records comes from
    one of the sources given; an empty list filters nothing.
    """
    limit, offset = _limit(limit), max(0, int(offset or 0))
    where = _asset_where(organization_id, q=q, filters=filters, stale_since=stale_since)
    total = (await db.execute(select(func.count()).select_from(OrganizationAsset).where(*where))).scalar() or 0
    assets = (
        (
            await db.execute(
                select(OrganizationAsset)
                .where(*where)
                .order_by(*_asset_order(sort, descending))
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    ids = [a.id for a in assets]
    seen: dict[uuid.UUID, list[tuple[Any, Any]]] = {}
    sources: dict[uuid.UUID, list[str]] = {}
    refs: dict[uuid.UUID, list[dict[str, str]]] = {}
    counts: dict[uuid.UUID, int] = {}
    if ids:
        for asset_id, source, external_id, first_seen, last_seen in (
            await db.execute(
                select(
                    OrganizationAssetSource.asset_id,
                    OrganizationAssetSource.source,
                    OrganizationAssetSource.external_id,
                    OrganizationAssetSource.fields["first_seen"].astext,
                    OrganizationAssetSource.last_seen_at,
                )
                .where(OrganizationAssetSource.asset_id.in_(ids))
                .order_by(OrganizationAssetSource.source, OrganizationAssetSource.external_id)
            )
        ).all():
            seen.setdefault(asset_id, []).append((first_seen, last_seen))
            names = sources.setdefault(asset_id, [])
            if source not in names:
                names.append(source)
            refs.setdefault(asset_id, []).append({"source": source, "external_id": external_id})
        await _attach_record_ids(db, organization_id, ids, refs)
        for asset_id, count in (
            await db.execute(
                select(OrganizationAssetSoftware.asset_id, func.count())
                .where(OrganizationAssetSoftware.asset_id.in_(ids))
                .group_by(OrganizationAssetSoftware.asset_id)
            )
        ).all():
            counts[asset_id] = int(count)
    items = [
        _summary(a, sources.get(a.id, []), int(counts.get(a.id, 0)), refs.get(a.id, []), seen.get(a.id, []))
        for a in assets
    ]
    if stale_since is not None and ids:
        stale = _stale_assets(organization_id, stale_since).where(OrganizationAssetSource.asset_id.in_(ids))
        unseen = {str(asset_id) for asset_id in (await db.execute(stale)).scalars()}
        for item in items:
            item[STALE] = item["id"] in unseen
    return Page(
        items=items,
        total=int(total),
        offset=offset,
        limit=limit,
    )


def _software_dict(row: OrganizationAssetSoftware) -> dict[str, Any]:
    from app.services.inventory.software_store import display_name

    return {
        "vendor": row.vendor,
        "product": row.product,
        # The name shown (#4148): ``vendor product`` unless the product already says the vendor.
        "name": display_name(row.vendor, row.product),
        # What the source reported before it was made readable (a Store app's certificate and package id).
        "raw_vendor": row.raw_vendor or None,
        "raw_product": row.raw_product or None,
        "version": row.version,
        "cpe": row.cpe,
        "purl": row.purl,
        "install_date": row.install_date or None,
        "bundled_in": row.bundled_in or None,
        "first_seen": row.first_seen_at.isoformat() if row.first_seen_at else None,
        "last_seen": row.last_seen_at.isoformat() if row.last_seen_at else None,
        "sources": list(row.sources or []),
        # The software version it installs (#1495): the software page links from here.
        "software_version_id": str(row.software_version_id) if row.software_version_id else None,
    }


async def get_asset(
    db: AsyncSession,
    organization_id: uuid.UUID,
    asset_id: uuid.UUID,
    *,
    software_offset: int = 0,
    software_limit: int = 100,
    software_q: str = "",
    stale_since: datetime | None = None,
) -> dict[str, Any] | None:
    """One asset with its fields and their origins, its source records and a page of its software.

    With *stale_since*, ``stale`` says whether no source has seen it since (#7459).

    ``software_q`` (#4040): a case-insensitive substring on vendor, product, version or purl narrows the
    software page, and ``software.total`` counts the matches.
    """
    asset = (
        await db.execute(
            select(OrganizationAsset).where(
                OrganizationAsset.organization_id == organization_id, OrganizationAsset.id == asset_id
            )
        )
    ).scalar_one_or_none()
    if asset is None:
        return None
    records = (
        (
            await db.execute(
                select(OrganizationAssetSource)
                .where(OrganizationAssetSource.asset_id == asset.id)
                .order_by(OrganizationAssetSource.source, OrganizationAssetSource.external_id)
            )
        )
        .scalars()
        .all()
    )
    limit, offset = _limit(software_limit), max(0, int(software_offset or 0))
    soft_where = OrganizationAssetSoftware.asset_id == asset.id
    needle = (software_q or "").strip().lower()
    if needle:
        soft_where = and_(
            soft_where,
            or_(
                *(
                    func.lower(func.coalesce(column, "")).contains(needle, autoescape=True)
                    for column in (
                        OrganizationAssetSoftware.vendor,
                        OrganizationAssetSoftware.product,
                        OrganizationAssetSoftware.version,
                        OrganizationAssetSoftware.purl,
                        # A Store app is still found by the package identity it was reported with (#4148).
                        OrganizationAssetSoftware.raw_product,
                    )
                )
            ),
        )
    soft_total = (
        await db.execute(select(func.count()).select_from(OrganizationAssetSoftware).where(soft_where))
    ).scalar() or 0
    software = (
        (
            await db.execute(
                select(OrganizationAssetSoftware)
                .where(soft_where)
                .order_by(
                    OrganizationAssetSoftware.vendor_key,
                    OrganizationAssetSoftware.product_key,
                    OrganizationAssetSoftware.version,
                )
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    # The software each row installs (#1495 slice 2): the asset page links every row to its software page.
    version_ids = {s.software_version_id for s in software if s.software_version_id}
    software_of: dict[uuid.UUID, uuid.UUID] = (
        {
            vid: sid
            for vid, sid in (
                await db.execute(
                    select(OrganizationSoftwareVersion.id, OrganizationSoftwareVersion.software_id).where(
                        OrganizationSoftwareVersion.id.in_(version_ids)
                    )
                )
            ).all()
        }
        if version_ids
        else {}
    )
    names = list(dict.fromkeys(r.source for r in records))
    detail_refs = {asset.id: [{"source": r.source, "external_id": r.external_id} for r in records]}
    await _attach_record_ids(db, organization_id, [asset.id], detail_refs)
    dates = [r.last_seen_at for r in records if r.last_seen_at is not None]
    seen = [((r.fields or {}).get("first_seen"), r.last_seen_at) for r in records]
    firsts = [identity.seen_span([span])[0] for span in seen]
    sources = [
        {
            **ref,
            "identifiers": r.identifiers or {},
            "fields": r.fields or {},
            "first_seen": first.isoformat() if first else None,
            "last_seen": r.last_seen_at.isoformat() if r.last_seen_at else None,
        }
        for r, ref, first in zip(records, detail_refs[asset.id], firsts, strict=True)
    ]
    # #7561: a retired, archived or decommissioned asset its sources saw after the mark.
    seen_again = await lifecycle.seen_after_mark(db, organization_id, sources)
    return {
        **_summary(asset, names, int(soft_total), seen=seen),
        **({"seen_after_mark": seen_again} if seen_again else {}),
        **({STALE: bool(dates) and max(dates) < stale_since} if stale_since is not None else {}),
        "groups": await asset_groups(db, organization_id, asset.id),
        # #1591 S3: the primary assets the asset supports (directly or through a group), with role and source.
        "primary_assets": await _asset_primary_assets(db, organization_id, asset.id),
        "fields": asset.fields or {},
        "explanation": identity.Canonical(
            id=asset.canonical_key, records=[], merged_on=list(asset.merged_on or [])
        ).explanation(),
        "possible_matches": asset.possible_matches or [],
        "records": sources,
        "software": {
            "items": [
                {
                    **_software_dict(s),
                    "software_id": (
                        str(software_of[s.software_version_id]) if s.software_version_id in software_of else None
                    ),
                }
                for s in software
            ],
            "total": int(soft_total),
            "offset": offset,
            "limit": limit,
        },
    }


async def _asset_primary_assets(
    db: AsyncSession, organization_id: uuid.UUID, asset_id: uuid.UUID
) -> list[dict[str, Any]]:
    from app.services.ctem.assets.primary_assets import asset_primary_assets

    return await asset_primary_assets(db, organization_id, asset_id)


async def asset_groups(db: AsyncSession, organization_id: uuid.UUID, asset_id: uuid.UUID) -> list[dict[str, str]]:
    """The asset groups any record of *asset_id* is a member of, each once, by name (#1556)."""
    rec, member, grp = OrganizationAssetRecord, OrganizationAssetGroupMember, OrganizationAssetGroup
    rows = (
        await db.execute(
            select(grp.id, grp.name, grp.source, grp.external_id, grp.fields["criticality"].as_string())
            .join(member, member.group_id == grp.id)
            .join(rec, rec.id == member.record_id)
            .where(grp.organization_id == organization_id, rec.asset_id == asset_id)
            .group_by(grp.id)
            .order_by(grp.name_key, grp.id)
            .limit(MAX_PAGE)
        )
    ).all()
    # source_id: the id the source module's own tools take, never ``id`` (#2714). criticality: the level a member
    # takes when no source and no person gives it one (#7355).
    return [
        {
            "id": str(gid),
            "name": str(name),
            "source": str(source),
            "source_id": str(external_id),
            "criticality": str(level or "unknown"),
        }
        for gid, name, source, external_id, level in rows
    ]


#: The most identifiers one lookup reads (a page of a platform's list, its hero).
MAX_LOOKUP_KEYS = 200
#: The identifier kinds another platform names an asset by: what it holds itself. A serial or a
#: cloud id is never guessed from a free value (``web-02`` would read as the serial ``WEB02``).
LOOKUP_KINDS: tuple[str, ...] = ("fqdn", "hostname", "mac", "ip")


#: A source reference another product holds for the same thing: ``<source>:<external id>``, e.g.
#: ``openaev:3f2a...`` for the OpenAEV asset both products imported. Matched exactly on the source
#: records, before the identifiers and the name, since it names one record of one source.
_SOURCE_REFERENCE = re.compile(r"^([a-z][a-z0-9_-]{1,79}):(\S{1,200})$")


def _source_reference(value: str) -> tuple[str, str] | None:
    """``(source, external_id)`` when *value* reads as a source reference, else ``None``."""
    found = _SOURCE_REFERENCE.match(value)
    return (found.group(1), found.group(2)) if found else None


#: The prefix of a source record id as the inventory change log names it (``record:<uuid>``).
_RECORD_PREFIX = "record:"


def record_reference(value: str) -> uuid.UUID | None:
    """The source record id *value* names (a bare UUID or ``record:<uuid>``), else ``None`` (#2702)."""
    text_value = value[len(_RECORD_PREFIX) :] if value.lower().startswith(_RECORD_PREFIX) else value
    try:
        return uuid.UUID(text_value.strip())
    except ValueError:
        return None


async def assets_of_records(
    db: AsyncSession, organization_id: uuid.UUID, record_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """The merged asset id of each source record of the organisation that is in an asset (#2702)."""
    if not record_ids:
        return {}
    rec = OrganizationAssetRecord
    rows = (
        await db.execute(
            select(rec.id, rec.asset_id).where(
                rec.organization_id == organization_id, rec.id.in_(list(record_ids)), rec.asset_id.is_not(None)
            )
        )
    ).all()
    return {record_id: asset_id for record_id, asset_id in rows}


#: The identifiers a source record holds that a value names only when it is exactly that value
#: (#5614): a device id, a serial and the record's own id at its source (its bare ``external_id``,
#: as a signal writes it, never ``<source>:<external_id>``). Compared case-insensitively, never
#: reshaped: ``web-02`` is never the serial ``WEB02``.
EXACT_ID_TIERS: tuple[str, ...] = ("device_id", "serial", "external_id")
#: A held value made of zeros alone (``00000000-0000-...``) names no machine.
_ZEROS = re.compile(r"^[0\W_]*$")
#: The shortest exact identifier read: a row number (``1``, ``42``) a source uses as its id names
#: nothing a signal would write.
_EXACT_MIN = 4


def _exact_key(value: Any) -> str:
    """*value* as an exact identifier compares (#5614): trimmed, lower case; ``""`` when it names nothing."""
    text_value = str(value or "").strip().lower()[:300]
    return "" if len(text_value) < _EXACT_MIN or _ZEROS.match(text_value) else text_value


def _exact_identifiers(external_id: Any, identifiers: Mapping[str, Any] | None) -> set[tuple[str, str]]:
    """The ``(kind, key)`` pairs of :data:`EXACT_ID_TIERS` one source record holds (#5614). Pure.

    A serial firmware wrote as a placeholder (``0``, ``TOBEFILLEDBYOEM``) is never held.
    """
    out: set[tuple[str, str]] = set()
    for kind in ("device_id", "serial"):
        values = (identifiers or {}).get(kind) or []
        if isinstance(values, str):
            values = [values]
        for raw in values:
            if kind == "serial" and not identity.normalize_identifier("serial", raw):
                continue
            if key := _exact_key(raw):
                out.add((kind, key))
    if key := _exact_key(external_id):
        out.add(("external_id", key))
    return out


def _lookup_keys(value: str) -> set[tuple[str, str]]:
    """The (kind, normalised value) pairs *value* may be: an FQDN and its hostname, a MAC, an IP,
    and the exact identifiers of :data:`EXACT_ID_TIERS` (#5614)."""
    keys = {(kind, key) for kind in LOOKUP_KINDS if (key := identity.normalize_identifier(kind, value))}
    if exact := _exact_key(value):
        keys |= {(kind, exact) for kind in EXACT_ID_TIERS}
    return keys


#: The readings of a value from the strongest to the weakest (#2803): a lookup answers the first
#: tier that holds an asset, never the union of every reading. ``reference`` (a source reference or
#: a source record id) is tried before these; ``name`` is the asset's exact name.
MATCH_TIERS: tuple[str, ...] = ("fqdn", "name", "hostname", "ip", "mac")
#: The tiers ``lookup_assets`` and the case reconcile read (#5614): :data:`MATCH_TIERS`, then the
#: exact identifiers, last, so a value one of the first tiers answers is answered as before.
LOOKUP_TIERS: tuple[str, ...] = (*MATCH_TIERS, *EXACT_ID_TIERS)
#: The most possible matches named for a value no tier answered.
MAX_POSSIBLE_MATCHES = 10


@dataclass
class IdentifierLookup:
    """What :func:`match_assets_by_identifier` answers: the assets found and the near misses."""

    #: Each value found, its asset summary with ``matches``, ``match_kind`` and ``ambiguous``.
    found: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Each FQDN value no asset holds as an FQDN or a name, with the assets its bare first label
    #: names: ``{"count": N, "items": [{"id", "name"}]}``. Never an answer, only a hint.
    possible: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: #6306: each value found ``ambiguous``, the ``(id, name)`` of the assets of its tier (at most
    #: :data:`MAX_POSSIBLE_MATCHES`, ordered as ``found`` reads them), so a caller that knows which of
    #: them the value is paired with can settle it. Never part of the ``lookup_assets`` answer.
    candidates: dict[str, list[tuple[str, str]]] = field(default_factory=dict)


def _hostname_fqdns(identifiers: Mapping[str, Any] | None) -> set[str]:
    """The FQDNs a record writes in its ``hostname`` field (``kibana.a.example.com``), normalised."""
    values = (identifiers or {}).get("hostname") or []
    if isinstance(values, str):
        values = [values]
    return {key for key in (identity.normalize_identifier("fqdn", v) for v in values) if key}


def _tiers(
    value: str,
    keys: set[tuple[str, str]],
    held: dict[tuple[str, str], set[uuid.UUID]],
    by_name: dict[str, set[uuid.UUID]],
    tiers: tuple[str, ...] = MATCH_TIERS,
) -> tuple[str, set[uuid.UUID], set[uuid.UUID]]:
    """``(match_kind, ids, possible)``: the strongest reading of *value* that holds an asset.

    A value that reads as an FQDN stops after the name tier: its bare first label (the derived
    hostname) is another host's name as often as its own, so those assets are only possible matches.
    The exact identifiers among *tiers* (#5614) are still read for it: an exact id is never a guess.
    """

    def held_by(kind: str) -> set[uuid.UUID]:
        if kind == "name":
            return set(by_name.get(_key(value), set()))
        ids: set[uuid.UUID] = set()
        for pair_kind, key in keys:
            if pair_kind == kind:
                ids |= held.get((pair_kind, key), set())
        return ids

    is_fqdn = any(kind == "fqdn" for kind, _ in keys)
    for kind in tiers:
        ids = held_by(kind)
        if is_fqdn and kind == "hostname":
            for exact in (t for t in tiers if t in EXACT_ID_TIERS):
                if found := held_by(exact):
                    return exact, found, set()
            return "", set(), ids
        if ids:
            return kind, ids, set()
    return "", set(), set()


@dataclass
class InventoryIdentity:
    """One merged asset as an identity match names it: its name, asset owner and first source (#4233, #5583).

    ``refs`` holds the ``(source, external_id)`` of each of its source records, so a caller can
    tell an asset held only by the record that raised a signal from one another source declares (#4371).
    ``ref_since`` holds when each of those records was first written (#5144), so a record written
    after a signal, by the same sighting, is never read as a declaration that predates it.
    """

    id: uuid.UUID
    name: str
    asset_owner: str = ""
    source: str = ""
    refs: set[tuple[str, str]] = field(default_factory=set)
    ref_since: dict[tuple[str, str], datetime] = field(default_factory=dict)


@dataclass
class IdentifierIndex:
    """The organisation's merged inventory by every identifier key, read once (#4233).

    :meth:`match` answers a value exactly as :func:`match_assets_by_identifier` reads its
    :data:`MATCH_TIERS` (the reference forms aside), so a caller that decides "is this host
    declared" over many hosts (the drift sweep, the re-scope rule) agrees with ``lookup_assets``
    without one scan of the source records per host.
    """

    held: dict[tuple[str, str], set[uuid.UUID]] = field(default_factory=dict)
    by_name: dict[str, set[uuid.UUID]] = field(default_factory=dict)
    assets: dict[uuid.UUID, InventoryIdentity] = field(default_factory=dict)

    def match(self, value: str, *, exact_ids: bool = False) -> tuple[str, list[InventoryIdentity]]:
        """``(match_kind, assets)`` of the strongest tier holding *value*, ordered by name; ``("", [])`` when none.

        *exact_ids* reads :data:`LOOKUP_TIERS` as ``lookup_assets`` does (#5614: device id, serial, bare
        source id); without it the tiers of :data:`MATCH_TIERS` alone, as the scope gate and drift read.
        """
        text_value = str(value or "").strip()
        if not text_value:
            return "", []
        tiers = LOOKUP_TIERS if exact_ids else MATCH_TIERS
        kind, ids, _possible = _tiers(text_value, _lookup_keys(text_value), self.held, self.by_name, tiers)
        found = sorted((self.assets[i] for i in ids if i in self.assets), key=lambda a: (_key(a.name), str(a.id)))
        return (kind, found) if found else ("", [])


def field_value(fields: Any, name: str) -> Any:
    """The SQL text of the *name* field's value in an asset's ``fields`` (``NULL`` when absent, #4152).

    ``fields->'<name>'->>'value'``: a field stored as a ``FieldValue.as_dict`` object reads its value; a
    bare scalar or a missing entry reads ``NULL``, as the Python read of the whole object answered.
    """
    return fields[name]["value"].astext


def owner_value(fields: Any) -> Any:
    """The SQL text of the asset owner's value in an asset's ``fields`` (#4152, #5583), ``NULL`` when absent."""
    return field_value(fields, "asset_owner")


async def identifier_index(db: AsyncSession, organization_id: uuid.UUID) -> IdentifierIndex:
    """The merged inventory of *organization_id* by identifier, for :meth:`IdentifierIndex.match` (#4233).

    #6303: three reads, then the build in the bulk CPU lane, never on the event loop: every source's
    identifiers are normalised, as :func:`match_assets_by_identifier` does (#5235).
    """
    from app.services.ctem.core.cpu_lanes import run_in_cpu_lane

    held = (
        await db.execute(
            select(
                OrganizationAssetSource.asset_id,
                OrganizationAssetSource.source,
                OrganizationAssetSource.external_id,
                OrganizationAssetSource.identifiers,
            ).where(OrganizationAssetSource.organization_id == organization_id)
        )
    ).all()
    # #5144: when each source record was first written, three columns per record.
    written = (
        await db.execute(
            select(
                OrganizationAssetRecord.source, OrganizationAssetRecord.external_id, OrganizationAssetRecord.created_at
            ).where(OrganizationAssetRecord.organization_id == organization_id)
        )
    ).all()
    asset = OrganizationAsset
    # The owner alone is read out of ``fields`` (#4152): the whole JSONB of every asset was decoded on the
    # event loop for one value, a 2.5 to 3.3 s web loop stall beside the product reads on ctem.one.
    assets = (
        await db.execute(
            select(asset.id, asset.name, asset.name_key, owner_value(asset.fields)).where(
                asset.organization_id == organization_id
            )
        )
    ).all()
    return await run_in_cpu_lane(partial(_build_identifier_index, held, written, assets), lane="bulk")


def _build_identifier_index(held: Sequence[Any], written: Sequence[Any], assets: Sequence[Any]) -> IdentifierIndex:
    """The :class:`IdentifierIndex` of the rows :func:`identifier_index` read. Pure."""
    out = IdentifierIndex()
    sources: dict[uuid.UUID, str] = {}
    refs: dict[uuid.UUID, set[tuple[str, str]]] = {}
    for asset_id, source, external_id, identifiers in held:
        sources.setdefault(asset_id, str(source or ""))
        refs.setdefault(asset_id, set()).add((str(source or ""), str(external_id or "")))
        record = identity.SourceRecord(source="lookup", external_id="", identifiers=dict(identifiers or {}))
        for kind in LOOKUP_KINDS:
            for key in record.keys(kind):
                out.held.setdefault((kind, key), set()).add(asset_id)
        for key in _hostname_fqdns(identifiers):
            out.held.setdefault(("fqdn", key), set()).add(asset_id)
        for pair in _exact_identifiers(external_id, identifiers):
            out.held.setdefault(pair, set()).add(asset_id)
    since: dict[tuple[str, str], datetime] = {}
    for source, external_id, created_at in written:
        if created_at is not None:
            since[(str(source or ""), str(external_id or ""))] = created_at
    for asset_id, name, name_key, owner in assets:
        out.by_name.setdefault(name_key, set()).add(asset_id)
        out.assets[asset_id] = InventoryIdentity(
            id=asset_id,
            name=str(name or ""),
            asset_owner=str(owner or ""),
            source=sources.get(asset_id, ""),
            refs=refs.get(asset_id, set()),
            ref_since={ref: since[ref] for ref in refs.get(asset_id, set()) if ref in since},
        )
    return out


async def assets_by_reference(
    db: AsyncSession, organization_id: uuid.UUID, values: Sequence[str]
) -> dict[str, set[uuid.UUID]]:
    """The assets each of *values* names as a source record id or ``<source>:<external id>`` (#6303).

    The first tier of :func:`match_assets_by_identifier`, which :class:`IdentifierIndex` leaves aside:
    two reads on their own index (the record's key, the source's unique reference), none when no value
    reads as a reference.
    """
    records = {v: rid for v in values if (rid := record_reference(v)) is not None}
    references = {v: ref for v in values if v not in records and (ref := _source_reference(v)) is not None}
    out: dict[str, set[uuid.UUID]] = {}
    of_records = await assets_of_records(db, organization_id, set(records.values()))
    for value, record_id in records.items():
        if (asset_id := of_records.get(record_id)) is not None:
            out[value] = {asset_id}
    if references:
        src = OrganizationAssetSource
        by_ref: dict[tuple[str, str], set[uuid.UUID]] = {}
        for asset_id, source, external_id in (
            await db.execute(
                select(src.asset_id, src.source, src.external_id).where(
                    src.organization_id == organization_id,
                    tuple_(src.source, src.external_id).in_(list(set(references.values()))),
                )
            )
        ).all():
            by_ref.setdefault((source, external_id), set()).add(asset_id)
        out.update({value: by_ref[ref] for value, ref in references.items() if ref in by_ref})
    return out


async def find_assets_by_identifier(
    db: AsyncSession,
    organization_id: uuid.UUID,
    values: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """The canonical asset each of *values* names, by the value as asked (see :func:`match_assets_by_identifier`)."""
    return (await match_assets_by_identifier(db, organization_id, values)).found


def _held_identifiers(
    sources: list[Any], wanted_references: set[tuple[str, str]]
) -> tuple[dict[tuple[str, str], set[uuid.UUID]], dict[tuple[str, str], set[uuid.UUID]]]:
    """#5235: the normalised identifiers every source row holds, and the asked source references found. Pure."""
    held: dict[tuple[str, str], set[uuid.UUID]] = {}
    by_reference: dict[tuple[str, str], set[uuid.UUID]] = {}
    for asset_id, source, external_id, identifiers in sources:
        if (source, external_id) in wanted_references:
            by_reference.setdefault((source, external_id), set()).add(asset_id)
        record = identity.SourceRecord(source="lookup", external_id="", identifiers=dict(identifiers or {}))
        for kind in LOOKUP_KINDS:
            for key in record.keys(kind):
                held.setdefault((kind, key), set()).add(asset_id)
        # A source that writes the full name in its hostname field holds that FQDN exactly too (#2803).
        for key in _hostname_fqdns(identifiers):
            held.setdefault(("fqdn", key), set()).add(asset_id)
        # #5614: a device id, a serial and the bare id at its source, each matched exactly.
        for pair in _exact_identifiers(external_id, identifiers):
            held.setdefault(pair, set()).add(asset_id)
    return held, by_reference


async def match_assets_by_identifier(
    db: AsyncSession,
    organization_id: uuid.UUID,
    values: Sequence[str],
) -> IdentifierLookup:
    """The canonical asset each of *values* names, by the value as asked, and the near misses.

    A value is read as every :data:`LOOKUP_KINDS` kind it can be (``web-02`` a
    hostname, ``10.0.0.5`` an IP, ``aa:bb:...`` a MAC, ``web-02.corp.example``
    an FQDN and the hostname ``web-02``), normalised as the identity engine
    compares them, and as an exact asset name. The readings are ranked, never
    unioned (#2803): a source reference ``<source>:<external id>`` or a source
    record id (a bare UUID or ``record:<uuid>``, #2702) first, then
    :data:`LOOKUP_TIERS` (exact FQDN, exact name, hostname, IP, MAC, then the
    exact device id, serial and bare source id, #5614); the first
    tier holding an asset answers. A value that is an FQDN never falls back to
    its bare first label: when no asset holds the FQDN or that name, it is
    absent from ``found`` and the assets of the hostname are listed in
    ``possible``. Each found entry says its ``match_kind`` (``reference``,
    ``fqdn``, ``name``, ``hostname``, ``ip``, ``mac``, ``device_id``, ``serial``,
    ``external_id``), ``matches`` the assets of
    that tier and ``ambiguous`` when several hold it (a shared IP): the first by
    name answers. The profile caps its rows at 5,000, so one scan of the records is bounded.
    """
    asked: dict[str, set[tuple[str, str]]] = {}
    references: dict[str, tuple[str, str]] = {}
    record_refs: dict[str, uuid.UUID] = {}
    for value in values[:MAX_LOOKUP_KEYS]:
        text_value = str(value or "").strip()
        if text_value and text_value not in asked:
            asked[text_value] = _lookup_keys(text_value)
            if (record_id := record_reference(text_value)) is not None:
                record_refs[text_value] = record_id
            elif (reference := _source_reference(text_value)) is not None:
                references[text_value] = reference
    if not asked:
        return IdentifierLookup()
    of_records = await assets_of_records(db, organization_id, set(record_refs.values()))
    sources = (
        await db.execute(
            select(
                OrganizationAssetSource.asset_id,
                OrganizationAssetSource.source,
                OrganizationAssetSource.external_id,
                OrganizationAssetSource.identifiers,
            ).where(OrganizationAssetSource.organization_id == organization_id)
        )
    ).all()
    from app.services.ctem.core.cpu_lanes import run_in_cpu_lane

    # #5235: every source's identifiers normalised (an ipaddress parse per value) in the CPU lane, never on
    # the event loop: on ctem.one this scan held the worker loop about 3 s per case view read.
    held, by_reference = await run_in_cpu_lane(
        partial(_held_identifiers, list(sources), set(references.values())), lane="bulk"
    )
    by_name: dict[str, set[uuid.UUID]] = {}
    names = {_key(v) for v in asked}
    for asset_id, name_key in (
        await db.execute(
            select(OrganizationAsset.id, OrganizationAsset.name_key).where(
                OrganizationAsset.organization_id == organization_id, OrganizationAsset.name_key.in_(names)
            )
        )
    ).all():
        by_name.setdefault(name_key, set()).add(asset_id)
    matched: dict[str, tuple[str, set[uuid.UUID]]] = {}
    near: dict[str, set[uuid.UUID]] = {}
    for value, keys in asked.items():
        if value in record_refs and (record_asset := of_records.get(record_refs[value])) is not None:
            matched[value] = ("reference", {record_asset})
            continue
        exact = by_reference.get(references[value], set()) if value in references else set()
        if exact:
            matched[value] = ("reference", exact)
            continue
        kind, ids, possible = _tiers(value, keys, held, by_name, LOOKUP_TIERS)
        if ids:
            matched[value] = (kind, ids)
        elif possible:
            near[value] = possible
    if not matched and not near:
        return IdentifierLookup()
    every = {i for _, ids in matched.values() for i in ids} | {i for ids in near.values() for i in ids}
    assets = {
        a.id: a
        for a in (await db.execute(select(OrganizationAsset).where(OrganizationAsset.id.in_(every)))).scalars().all()
    }

    def _ordered(ids: set[uuid.UUID]) -> list[OrganizationAsset]:
        return sorted((assets[i] for i in ids if i in assets), key=lambda a: (a.name_key, a.canonical_key))

    out = IdentifierLookup()
    for value, (kind, ids) in matched.items():
        found = _ordered(ids)
        if found:
            summary = _summary(found[0], [], 0)
            out.found[value] = {
                "id": summary["id"],
                "name": summary["name"],
                "category": summary["category"],
                "criticality": summary["criticality"],
                "internet_facing": summary["internet_facing"],
                "asset_owner": summary["asset_owner"],
                "matches": len(found),
                "match_kind": kind,
                "ambiguous": len(found) > 1,
            }
            if len(found) > 1:
                out.candidates[value] = [
                    (str(a.id), str(_summary(a, [], 0)["name"] or value)) for a in found[:MAX_POSSIBLE_MATCHES]
                ]
    for value, ids in near.items():
        candidates = _ordered(ids)
        if candidates:
            out.possible[value] = {
                "count": len(candidates),
                "items": [
                    {"id": str(a.id), "name": _summary(a, [], 0)["name"]} for a in candidates[:MAX_POSSIBLE_MATCHES]
                ],
            }
    return out


async def assets_of_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    product: str,
    vendor: str = "",
    version: str = "",
    offset: int = 0,
    limit: int = 50,
) -> Page:
    """The assets running *product* (and *vendor*, *version* when given), with the version each runs."""
    limit, offset = _limit(limit), max(0, int(offset or 0))
    where = [
        OrganizationAssetSoftware.organization_id == organization_id,
        OrganizationAssetSoftware.product_key == _key(product),
    ]
    if vendor.strip():
        where.append(OrganizationAssetSoftware.vendor_key == _key(vendor))
    if version.strip():
        where.append(OrganizationAssetSoftware.version == version.strip())
    total = (await db.execute(select(func.count()).select_from(OrganizationAssetSoftware).where(*where))).scalar() or 0
    rows = (
        await db.execute(
            select(OrganizationAssetSoftware, OrganizationAsset.name)
            .join(OrganizationAsset, OrganizationAsset.id == OrganizationAssetSoftware.asset_id)
            .where(*where)
            .order_by(OrganizationAsset.name_key, OrganizationAssetSoftware.version, OrganizationAsset.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return Page(
        items=[{"asset_id": str(s.asset_id), "asset_name": name, **_software_dict(s)} for s, name in rows],
        total=int(total),
        offset=offset,
        limit=limit,
    )
