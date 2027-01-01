# SPDX-License-Identifier: Apache-2.0

"""The inventory query surface agents read (#2443, slice S1).

An organization's inventory runs to thousands of assets and software: no agent
reads it from its prompt or pages a category end to end. Every function here
answers ONE question with SQL paging, filtering, counting and grouping done by
PostgreSQL over ``organization_asset_store`` / ``organization_software_store``
tables, never a full load into Python:

- :func:`search_assets` filters and pages the canonical assets.
- :func:`get_asset` reads one asset (by id or 8+ hex prefix) with its software page,
  its groups and the primary assets it supports.
- :func:`lookup_assets` resolves hostnames, IPs, FQDNs, MACs and ``source:id`` references.
- :func:`search_software` / :func:`get_software` page the Software entities.
- :func:`find_assets_running` answers "which assets run X (in this version range),
  directly or through a dependency".
- :func:`aggregate_inventory` counts assets or software by one field.
- :func:`list_asset_groups`, :func:`list_primary_assets` and
  :func:`list_inventory_changes` read groups, primary assets and the change log.

The renderers (:func:`render`) quarantine the stored values as untrusted data:
an asset's name or a software's description is third-party text.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory_primary_assets import InventoryPrimaryAsset
from app.models.organization_asset import (
    OrganizationAsset,
    OrganizationAssetSoftware,
    OrganizationAssetSource,
    OrganizationSoftware,
    OrganizationSoftwareDependency,
    OrganizationSoftwareVersion,
)
from app.models.organization_asset_record import (
    OrganizationAssetGroup,
    OrganizationAssetGroupMember,
    OrganizationAssetRecord,
    OrganizationPrimaryAssetLink,
)
from app.services.ctem.assets.fixed_version import compare_versions
from app.services.ctem.assets.inventory_rows import PACKAGE_ID, keys_match, publisher_key
from app.services.inventory import asset_store as store
from app.services.inventory import software_store, systems
from app.services.inventory.source_catalog import INVENTORY_SOURCES
from app.services.organization.profile import ASSET_CATEGORIES

#: Rows one page answers by default and at most.
DEFAULT_PAGE = 50
MAX_PAGE = 200
#: How many distinct values one aggregation answers at most (the rest are summed as ``other``).
MAX_BUCKETS = 100
#: How many installed versions one range filter compares at most; a product with more is
#: answered with the versions compared and ``truncated`` true, never silently.
MAX_RANGE_VERSIONS = 5000
#: How far a dependency walk goes (versions reached).
MAX_WALK = software_store.MAX_WALK
#: How many software one product name is read against at most before the match is decided (#2748).
MAX_PRODUCT_CANDIDATES = 1000
#: How many software a miss names as near matches (``similar_products``) and a hit names (``products_matched``).
MAX_SIMILAR = 10
MAX_PRODUCTS_NAMED = 20
#: How many assets whose name carries the product a miss names (``assets_named``), and the words it tries (#7562).
MAX_ASSETS_NAMED = 5
MAX_NAME_WORDS = 8
#: The shortest text read inside a name: a shorter one must be a word of it (``go`` is not in ``google-1``).
MIN_NAME_TEXT = 3

#: Fields an asset aggregation groups by: the asset's merged fields, plus ``source``.
ASSET_GROUP_FIELDS: tuple[str, ...] = (
    "category",
    "subcategory",
    "criticality",
    "internet_facing",
    "os_family",
    "environment",
    # The asset owner and the device user (#5583); the CTEM owner is read with the asset owner tools.
    "asset_owner",
    "device_user",
    "status",
    "source",
    "last_seen_age",
    # #5458: the assets per normalised name; a bucket counting 2 or more is a name held by several assets.
    "name_key",
)
#: The buckets of ``last_seen_age``: days since the newest sighting by any source, upper bound included.
LAST_SEEN_AGE_BUCKETS: tuple[tuple[str, int], ...] = (("0-7d", 7), ("8-30d", 30), ("31-90d", 90))
LAST_SEEN_OLDER = "over-90d"
LAST_SEEN_NEVER = "never"
#: Fields a software aggregation groups by.
SOFTWARE_GROUP_FIELDS: tuple[str, ...] = ("software_type", "vendor", "origin", "cpe_state")

#: The inventory sources whose sync can write each asset category (#4605), by name, as the source catalog
#: declares them. A manual, CSV or module entry can hold any category and is not listed. Every category of the
#: profile's taxonomy is a key.
CATEGORY_SOURCES: dict[str, tuple[str, ...]] = {
    category: tuple(sorted(source.key for source in INVENTORY_SOURCES if category in source.categories))
    for category in ASSET_CATEGORIES
}
#: The asset categories that hold no operating system (#6011): an OS query never answers one of them
#: through a software row (a code repository's SBOM lists crates, not the system of a host).
NO_OS_CATEGORIES = frozenset({"source_code", "identity", "saas_application"})
#: What a zero of an uncovered category means, said with every coverage block (#4605).
COVERAGE_NOTE = "0 means not inventoried, not not affected"


class QueryError(ValueError):
    """A query the inventory cannot answer as asked; the message says how to ask it."""


def _limit(limit: object) -> int:
    try:
        value = int(str(limit or DEFAULT_PAGE))
    except ValueError:
        value = DEFAULT_PAGE
    return max(1, min(value, MAX_PAGE))


def _offset(offset: object) -> int:
    try:
        return max(0, int(str(offset or 0)))
    except ValueError:
        return 0


def _key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def page(items: list[dict[str, Any]], *, total: int, offset: int, limit: int, **extra: Any) -> dict[str, Any]:
    """A page as every function answers it: the rows, the position and the next offset (``None``: the end)."""
    nxt = offset + len(items)
    return {
        "items": items,
        "total": int(total),
        "offset": offset,
        "limit": limit,
        "next_offset": nxt if nxt < total else None,
        **extra,
    }


# ── Assets ────────────────────────────────────────────────────────────────


def _filters(
    *,
    category: Sequence[str] | str = (),
    criticality: Sequence[str] | str = (),
    internet_facing: Sequence[str] | str = (),
    os_family: Sequence[str] | str = (),
    subcategory: Sequence[str] | str = (),
    source: Sequence[str] | str = (),
    group: Sequence[str] | str = (),
    status: Sequence[str] | str = (),
    stale: bool | None = None,
) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name, value in (
        ("category", category),
        ("criticality", criticality),
        ("internet_facing", internet_facing),
        ("os_family", os_family),
        ("subcategory", subcategory),
        ("source", source),
        ("group", group),
        ("status", status),
        (store.STALE, () if stale is None else str(bool(stale)).lower()),
    ):
        values = [value] if isinstance(value, str) else list(value or ())
        values = [str(v).strip() for v in values if str(v or "").strip()]
        if values:
            out[name] = values
    return out


async def search_assets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    query: str = "",
    offset: object = 0,
    limit: object = DEFAULT_PAGE,
    **filters: Any,
) -> dict[str, Any]:
    """The canonical assets matching *query* (name, OS, owner) and *filters*, one SQL page.

    A filter that matches nothing answers ``held``: the values that field does hold.
    """
    wanted = _filters(**filters)
    size, start = _limit(limit), _offset(offset)
    from app.services.ctem.assets.live_devices import stale_since

    found = await store.list_assets(
        db,
        organization_id,
        q=str(query or ""),
        offset=start,
        limit=size,
        filters=wanted,
        stale_since=await stale_since(db, organization_id),
    )
    held = await store.held_values(db, organization_id, wanted) if not found.total and wanted else None
    items = [compact_asset(item) for item in found.items]
    extra: dict[str, Any] = {"held": held} if held else {}
    asked = [c.strip().lower() for c in wanted.get("category", []) if c.strip().lower() in CATEGORY_SOURCES]
    if not found.total and asked:
        # #4605: a category no source inventories answers why it is empty, never a bare 0.
        coverage = await category_coverage(db, organization_id, asked)
        if coverage:
            extra["coverage"] = coverage
    return page(items, total=found.total, offset=start, limit=size, **extra)


async def _category_counts(db: AsyncSession, organization_id: uuid.UUID, *where: Any) -> dict[str, int]:
    """The organization's assets per category (lower-cased), those matching *where* alone: one statement."""
    value = func.lower(func.coalesce(store._field_value("category"), ""))
    rows = (
        await db.execute(
            select(value, func.count())
            .select_from(OrganizationAsset)
            .where(OrganizationAsset.organization_id == organization_id, *where)
            .group_by(value)
        )
    ).all()
    return {str(v): int(c) for v, c in rows}


async def _connected_sources(db: AsyncSession, organization_id: uuid.UUID) -> set[str]:
    """The sources that reported at least one asset of the organization: one statement."""
    src = OrganizationAssetSource
    rows = await db.execute(select(src.source).where(src.organization_id == organization_id).distinct())
    return {str(s).strip().lower() for s in rows.scalars() if s}


def coverage_entry(category: str, connected: set[str]) -> dict[str, Any]:
    """The coverage block of one category the inventory holds no asset of (pure, #4605).

    ``covered_by`` names the connected sources that can write the category (they report none);
    ``sources_that_would`` every source whose sync writes it, to connect when ``covered_by`` is empty.
    """
    would = CATEGORY_SOURCES.get(category, ())
    covered = sorted(s for s in connected if s in would)
    if covered:
        note = (
            f"{', '.join(covered)} can inventory {category} assets and reported none; an asset these sources "
            f"do not reach is not inventoried: {COVERAGE_NOTE}"
        )
    elif would:
        note = f"no connected source inventories {category} assets: {COVERAGE_NOTE}"
    else:
        note = f"no inventory source syncs {category} assets, only a manual, CSV or module entry: {COVERAGE_NOTE}"
    return {
        "category": category,
        "inventoried": 0,
        "covered_by": covered,
        "note": note,
        "sources_that_would": list(would),
    }


async def category_coverage(
    db: AsyncSession, organization_id: uuid.UUID, categories: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    """The coverage blocks of *categories* (default: every category) holding no asset (#4605).

    A category with assets answers nothing: the zero of a filtered read is then a real zero.
    """
    wanted = list(dict.fromkeys(categories)) if categories is not None else list(CATEGORY_SOURCES)
    counts = await _category_counts(db, organization_id)
    empty = [c for c in wanted if c in CATEGORY_SOURCES and not counts.get(c)]
    if not empty:
        return []
    connected = await _connected_sources(db, organization_id)
    return [coverage_entry(c, connected) for c in empty]


async def _uncovered(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, Any]:
    """What a zero of a product search carries (#4605, #7176): the categories no connected source inventories."""
    blocks = await category_coverage(db, organization_id)
    uncovered = [
        {"category": b["category"], "sources_that_would": b["sources_that_would"]}
        for b in blocks
        if not b["covered_by"] and b["category"] != "generic_asset"
    ]
    return {
        "uncovered": uncovered,
        "note": (
            "an asset of an uncovered category (a firewall, a router, an appliance) is not in the inventory: "
            f"{COVERAGE_NOTE}"
        ),
    }


def source_ids(records: Any) -> list[dict[str, str]]:
    """Each source's own id of an asset (#2385): the id a module tool takes, never the inventory id."""
    pairs: list[dict[str, str]] = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        pair = {
            "source": str(record.get("source") or "").strip(),
            "external_id": str(record.get("external_id") or "").strip(),
        }
        if pair["source"] and pair["external_id"] and pair not in pairs:
            pairs.append(pair)
    return pairs


def compact_asset(item: Any) -> Any:
    """A search row without its source records, their (source, external_id) pairs kept (#2385, from list_ctem_assets)."""
    if not isinstance(item, dict) or "records" not in item:
        return item
    compact = {k: v for k, v in item.items() if k != "records"}
    compact["source_ids"] = source_ids(item.get("records"))
    return compact


async def get_asset(
    db: AsyncSession,
    organization_id: uuid.UUID,
    asset: str,
    *,
    software_offset: object = 0,
    software_limit: object = DEFAULT_PAGE,
) -> dict[str, Any] | None:
    """One asset by id, 8+ hex prefix or exact identifier, with its software page, groups and primary assets."""
    from app.services.ctem.assets.live_devices import stale_since
    from app.services.ctem.assets.primary_assets import asset_primary_assets

    resolved = await _resolve_asset(db, organization_id, asset)
    if resolved is None:
        return None
    asset_id, match_kind, matches = resolved
    detail = await store.get_asset(
        db,
        organization_id,
        asset_id,
        software_offset=_offset(software_offset),
        software_limit=_limit(software_limit),
        stale_since=await stale_since(db, organization_id),
    )
    if detail is None:
        return None
    detail["primary_assets"] = await asset_primary_assets(db, organization_id, asset_id)
    # How the asked value named it (#2803): an id, or the identifier tier that answered, and how many
    # assets that tier holds, so a weak or shared reading is never read as an exact hit.
    detail["match_kind"] = match_kind
    if matches > 1:
        detail["ambiguous"] = True
        detail["matches"] = matches
    return detail


async def _resolve_asset(db: AsyncSession, organization_id: uuid.UUID, ref: str) -> tuple[uuid.UUID, str, int] | None:
    """``(asset id, match_kind, matches)`` for *ref*: an id, an 8+ hex prefix or an identifier (#2803)."""
    text = str(ref or "").strip()
    if not text:
        return None
    if (exact := store.record_reference(text)) is not None:
        # An asset id answers as is; a source record id (what the change log names) answers its merged asset (#2702).
        is_asset = (
            await db.execute(
                select(OrganizationAsset.id).where(
                    OrganizationAsset.organization_id == organization_id, OrganizationAsset.id == exact
                )
            )
        ).first()
        if is_asset is not None:
            return exact, "id", 1
        record_asset = (await store.assets_of_records(db, organization_id, [exact])).get(exact)
        return (record_asset, "reference", 1) if record_asset is not None else None
    prefix = store.id_prefix(text)
    if prefix is not None:
        rows = (
            await db.execute(
                select(OrganizationAsset.id)
                .where(
                    OrganizationAsset.organization_id == organization_id,
                    cast(OrganizationAsset.id, String).like(f"{prefix}%"),
                )
                .limit(2)
            )
        ).all()
        if len(rows) == 1:
            return uuid.UUID(str(rows[0][0])), "id", 1
    found = await store.find_assets_by_identifier(db, organization_id, [text])
    hit = found.get(text)
    return (uuid.UUID(hit["id"]), str(hit["match_kind"]), int(hit["matches"])) if hit else None


async def group_source_id(
    db: AsyncSession, group_ref: str, *, source: str, organization_id: uuid.UUID | None = None
) -> str | None:
    """The *source*'s own id of the inventory asset group *group_ref* names (its inventory id), else ``None`` (#2714).

    A source module's tools take the source's id, never the inventory row id: this maps one to the
    other for a group synced from *source*. *organization_id* defaults to the primary organization.
    """
    try:
        group_id = uuid.UUID(str(group_ref or "").strip())
    except ValueError:
        return None
    if organization_id is None:
        from app.services.organization.profile import current_version

        organization_id = getattr(await current_version(db), "organization_id", None)
        if not isinstance(organization_id, uuid.UUID):
            return None
    grp = OrganizationAssetGroup
    value = (
        await db.execute(
            select(grp.external_id).where(
                grp.organization_id == organization_id, grp.id == group_id, grp.source == source
            )
        )
    ).scalar()
    return str(value) if value else None


async def lookup_assets(db: AsyncSession, organization_id: uuid.UUID, values: Sequence[str]) -> dict[str, Any]:
    """The asset each value names (hostname, FQDN, IP, MAC, ``source:external_id``, a record id or exact name).

    Each found entry says its ``match_kind`` and ``ambiguous`` (#2803). An FQDN no asset holds is
    ``not_found`` even when its first label is a hostname; those assets are listed under
    ``possible_matches`` only, never answered.
    """
    asked = [str(v).strip() for v in values if str(v or "").strip()][: store.MAX_LOOKUP_KEYS]
    looked = await store.match_assets_by_identifier(db, organization_id, asked)
    answer: dict[str, Any] = {"found": looked.found, "not_found": [v for v in asked if v not in looked.found]}
    if looked.possible:
        answer["possible_matches"] = looked.possible
    return answer


# ── Software ──────────────────────────────────────────────────────────────


async def search_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    query: str = "",
    software_type: Sequence[str] | str = (),
    vendor: str = "",
    origin: Sequence[str] | str = (),
    cpe_state: Sequence[str] | str = (),
    unknown_version: bool | None = None,
    offset: object = 0,
    limit: object = DEFAULT_PAGE,
) -> dict[str, Any]:
    """The Software entities matching *query* (name, vendor, product, CPE) and the filters, one SQL page.

    Every word of *query* must be found in the name, vendor or product, with ``_ - . /`` read as a
    space on both sides (#5408). A search that finds nothing answers a ``hint`` and the ``coverage``
    of the inventory (#7176): a zero is not proof the software is absent. The hint says what the filters
    removed (``without_filters``) and, for an operating system, how many assets hold it on their own
    fields (``operating_system``), since many are never listed as software (#7559). When neither explains
    the zero, it names the assets whose name carries the text (``assets_named``, #7562).
    """
    size, start = _limit(limit), _offset(offset)
    found = await software_store.list_software(
        db,
        organization_id,
        q=str(query or ""),
        software_type=software_type or "",
        vendor=str(vendor or ""),
        origin=origin or "",
        cpe_state=cpe_state or "",
        unknown_version=unknown_version,
        offset=start,
        limit=size,
    )
    if not found.total and str(query or "").strip():
        filters = (software_type, vendor, origin, cpe_state)
        filtered = unknown_version is not None or any(software_store._values(f or "") for f in filters)
        extra = await _why_no_software(db, organization_id, str(query), str(vendor or ""), filtered=filtered)
        coverage = await _uncovered(db, organization_id)
        return page([], total=0, offset=start, limit=size, **extra, coverage=coverage)
    return page(list(found.items), total=found.total, offset=start, limit=size)


async def _why_no_software(
    db: AsyncSession, organization_id: uuid.UUID, query: str, vendor: str, *, filtered: bool
) -> dict[str, Any]:
    """The ``hint`` of a software search that found nothing, with the counts behind it (#7559).

    Two facts make such a zero misleading: the filters removed the rows the text matches, and the text
    names an operating system, which a source may write on the asset alone. Neither: the plain hint, behind
    the assets whose name carries the text when there are some (:func:`_assets_named`).
    """
    extra: dict[str, Any] = {}
    hints: list[str] = []
    removed = await software_store.types_matching(db, organization_id, query) if filtered else {}
    if removed:
        total = sum(removed.values())
        extra["without_filters"] = {"total": total, "types": removed}
        types = ", ".join(f"{kind}: {count}" for kind, count in removed.items())
        hints.append(
            f"The filters removed every match: without them this text matches {total} software ({types}). "
            "Search again without the filters to read them."
        )
    # A release past a closing number (``Windows Server 2012 R2``) is read by ``family_of`` alone.
    family = operating_system_named(query, vendor) or systems.family_of(query)
    held = await _system_values(db, organization_id, family) if family and systems.published_by(family, vendor) else {}
    if held:
        assets = sum(held.values())
        extra["operating_system"] = {
            "family": family,
            "assets": assets,
            "os_family": list(held)[: store.MAX_HELD_VALUES],
        }
        hints.append(
            f"{family} is an operating system: it is held on the assets (os_family, os_version), not always as "
            f"software. Assets of this family, every release and edition, servers and workstations: {assets}. "
            "search_assets(os_family=...) with the values of operating_system.os_family lists them all; "
            f'find_assets_running(product="{family}") reads the systems listed as software first, and these '
            "assets only when there is none."
        )
    if hints:
        return {"hint": " ".join(hints), **extra}
    named = await _assets_named(db, organization_id, query, vendor)
    return {**named, "hint": f"{named['hint']} {NO_SOFTWARE_HINT}" if named else NO_SOFTWARE_HINT}


#: What a software search that found nothing answers beside its zero (#5408).
NO_SOFTWARE_HINT = (
    "Nothing matched this text, which does not prove the software is absent: try one word of the "
    "product or its vendor, then find_assets_running or get_software on the product name."
)


def _word_of(column: Any, word: str) -> Any:
    """Whether *word* (in search form) is a word of *column*: no letter touches it (``esxi`` in ``esxi01``)."""
    pattern = f"(^|[^[:alpha:]]){re.escape(word)}($|[^[:alpha:]])"
    return software_store.search_column(column).regexp_match(pattern)


async def _telling_words(db: AsyncSession, organization_id: uuid.UUID, text: str, vendor: str) -> list[str]:
    """The words of *text* an asset's name carries and no recorded software does: one statement (#7562).

    A word another software carries (``VMware``, ``Server``) tells its publisher or its kind, not the
    product that is missing. Language packages are left out of that test: a build lists thousands, named
    with ordinary words. So are *vendor*'s own words, numbers and words under :data:`MIN_NAME_TEXT`.
    """
    asked = set(software_store.search_terms(vendor))
    words = [
        word
        for word in dict.fromkeys(software_store.search_terms(text))
        if len(word) >= MIN_NAME_TEXT and word not in asked and any(c.isalpha() for c in word)
    ][:MAX_NAME_WORDS]
    if not words:
        return []
    asset, soft = OrganizationAsset, OrganizationSoftware
    tells = [
        and_(
            select(asset.id).where(asset.organization_id == organization_id, _word_of(asset.name_key, word)).exists(),
            ~select(soft.id)
            .where(
                soft.organization_id == organization_id,
                soft.ecosystem == "",
                or_(*(_word_of(c, word) for c in (soft.name_key, soft.vendor_key, soft.product_key))),
            )
            .exists(),
        )
        for word in words
    ]
    row = (await db.execute(select(*tells))).one()
    return [word for word, telling in zip(words, row, strict=True) if telling]


async def _assets_named(db: AsyncSession, organization_id: uuid.UUID, text: str, vendor: str = "") -> dict[str, Any]:
    """The assets whose NAME carries a product no software matched, with the ``hint`` to read them (#7562).

    A server may be known by its name alone, its system and software never recorded. The name only, never
    the owner nor the device user :func:`search_assets` reads too. The whole text is looked for first, its
    separators folded as a software search folds them; when no name holds it, each of its telling words
    (:func:`_telling_words`: ``VMware ESXi`` finds ``esxi-001``). ``total`` is exact, the list short, the
    categories that hold no system (a code repository) last. Empty when no name matches.
    """
    asset, whole = OrganizationAsset, software_store.search_key(text)
    if not whole:
        return {}
    if len(whole) < MIN_NAME_TEXT:
        carries = _word_of(asset.name_key, whole)
    else:
        carries = software_store.search_column(asset.name_key).contains(whole, autoescape=True)
    words, categories = [whole], await _category_counts(db, organization_id, carries)
    if not categories:
        words = await _telling_words(db, organization_id, text, vendor)
        if not words:
            return {}
        carries = or_(*(_word_of(asset.name_key, word) for word in words))
        categories = await _category_counts(db, organization_id, carries)
    category = func.lower(func.coalesce(store._field_value("category"), ""))
    rows = await db.execute(
        select(asset.id, asset.name, category)
        .where(asset.organization_id == organization_id, carries)
        .order_by(case((category.in_(sorted(NO_OS_CATEGORIES)), 1), else_=0), asset.name_key, asset.id)
        .limit(MAX_ASSETS_NAMED)
    )
    items = [{"id": str(asset_id), "name": name, "category": kind} for asset_id, name, kind in rows.all()]
    total = sum(categories.values())
    said = ", ".join(f'"{word}"' for word in words)
    hint = (
        f"No software matched, but {total} asset{' carries' if total == 1 else 's carry'} {said} in the name "
        "(assets_named). A name is a lead, not proof: what the asset runs may not be recorded. Read it with "
        "get_asset before concluding."
    )
    if total > len(items):
        hint += f" The first {len(items)} are listed; search_assets on that text pages the others."
    return {
        "hint": hint,
        "assets_named": {"total": total, "words": words, "categories": categories, "items": items},
    }


async def get_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    software: str,
    *,
    installations_offset: object = 0,
    installations_limit: object = DEFAULT_PAGE,
) -> dict[str, Any] | None:
    """One software by id or exact name (``vendor product``), with versions, a page of installations and edges.

    A language package is named ``ecosystem:name`` (``npm:tar``) or by its purl (``pkg:npm/tar``) when its
    name is shared with another ecosystem (#3910); a bare name that several software carry answers
    ``ambiguous`` with each ``candidates`` entry (id, name, ecosystem, purl) instead of nothing.
    """
    found = await _resolve_software(db, organization_id, software)
    if isinstance(found, list):
        return {"ambiguous": True, "software": str(software or "").strip(), "candidates": found}
    software_id = found
    if software_id is None:
        return None
    return await software_store.get_software(
        db,
        organization_id,
        software_id,
        installations_offset=_offset(installations_offset),
        installations_limit=_limit(installations_limit),
    )


#: The most candidates an ambiguous software name answers.
MAX_SOFTWARE_CANDIDATES = 20


def _software_ref(text: str) -> tuple[str, str | None]:
    """``(name, ecosystem)`` of a software reference: ``npm:tar`` and ``pkg:npm/tar@7`` name an ecosystem (#3910)."""
    from app.services.ctem.assets.product_identity import ECOSYSTEM_TARGETS, purl_fields

    if text.lower().startswith("pkg:"):
        fields = purl_fields(text)
        if fields and fields[0] in ECOSYSTEM_TARGETS:
            return fields[1], fields[0]
        return text, None
    head, sep, rest = text.partition(":")
    if sep and rest.strip() and head.strip().lower() in ECOSYSTEM_TARGETS:
        return rest.strip(), head.strip().lower()
    return text, None


async def _resolve_software(
    db: AsyncSession, organization_id: uuid.UUID, ref: str
) -> uuid.UUID | list[dict[str, Any]] | None:
    """The software *ref* names: an id, else one software, else the candidates when several match.

    A name matches a software by its shown name or its product (#4119): ``Google Chrome`` names
    the record named so and every record whose product is ``Google Chrome``, whatever its vendor.
    """
    text = str(ref or "").strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except ValueError:
        pass
    name, ecosystem = _software_ref(text)
    soft = OrganizationSoftware
    scope = [soft.organization_id == organization_id]
    if ecosystem is not None:
        scope.append(soft.ecosystem == ecosystem)
    # Every software the name or the product key names, read together (#4119): two records of one
    # product (two publishers, or one left unmerged) are answered as candidates, never one silently.
    key = _key(name)
    rows = (
        await db.execute(
            select(soft.id, soft.name, soft.ecosystem, soft.purl)
            .where(*scope, or_(soft.name_key == key, soft.product_key == key))
            .order_by(soft.ecosystem, soft.id)
            .limit(MAX_SOFTWARE_CANDIDATES)
        )
    ).all()
    unique = list({str(row[0]): row for row in rows}.values())
    if len(unique) == 1:
        return uuid.UUID(str(unique[0][0]))
    candidates = [
        {"id": str(sid), "name": label, "ecosystem": eco or "", "purl": purl or ""} for sid, label, eco, purl in unique
    ]
    return candidates or None


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _language_package(ecosystem: object, purl: object) -> bool:
    """Whether a software row is a language package (#6011): an ecosystem, or the purl of a package type.

    A cargo crate or an npm package named ``windows`` or ``linux`` is a library a build pulls in,
    never the operating system a host runs.
    """
    from app.services.ctem.assets.product_identity import ECOSYSTEM_TARGETS, purl_fields

    if str(ecosystem or "").strip():
        return True
    text = str(purl or "").strip()
    fields = purl_fields(text) if text.lower().startswith("pkg:") else None
    return fields is not None and fields[0] in ECOSYSTEM_TARGETS


async def _software_named(
    db: AsyncSession, organization_id: uuid.UUID, product: str, vendor: str, *, packages: bool = True
) -> list[tuple[uuid.UUID, str]]:
    """The software a product name stands for, ``(id, name)`` (#2748).

    A software id (the id :func:`search_software` answers) names that software. A name matches
    a software whose product key is the name, or by the rule a CTEM case reads
    (``inventory_rows.keys_match``): behind its publisher (``thunderbird`` is vendor
    ``Mozilla`` product ``Mozilla Thunderbird``) and without the trailing architecture, locale
    and version qualifiers device inventories write (``Mozilla Thunderbird (x64 fr)``,
    ``Oracle VirtualBox 7.2.6``). An edition word is not a qualifier: ``Mozilla Thunderbird ESR``
    is not ``Mozilla Thunderbird``. One bounded read, then the match on the candidates.

    The read fetches every row the match could accept (#5411): the record's shown name, as
    :func:`_resolve_software` (``get_software``) reads it, and the product behind the label's
    publisher words (``Google Chrome`` reads the record of vendor ``google`` product ``chrome``),
    so a name and its short product answer the same software. A record behind a trailing
    ``for <platform>`` (``litellm_for_mac``, ``Google Chrome for Linux``) is the same product too.

    A package-qualified name (``cargo:windows``, ``pkg:cargo/windows``) reads that ecosystem's rows
    only, as :func:`_resolve_software` does (#3910). With *packages* false, the language packages
    (:func:`_language_package`) are left out: an operating system is never a crate (#6011).
    """
    soft = OrganizationSoftware
    where: list[Any] = [soft.organization_id == organization_id]
    if vendor.strip():
        where.append(soft.vendor_key == _key(vendor))
    text = product.strip()
    try:
        software_id = uuid.UUID(text)
    except ValueError:
        software_id = None
    if software_id is not None:
        by_id = (
            await db.execute(
                select(soft.id, soft.name, soft.ecosystem, soft.purl).where(*where, soft.id == software_id)
            )
        ).all()
        return [(row[0], str(row[1] or "")) for row in by_id if packages or not _language_package(row[2], row[3])]
    text, ecosystem = _software_ref(text)
    if ecosystem is not None:
        where.append(soft.ecosystem == ecosystem)
    key = _key(text)
    # The search form too (#5408): ``.NET Framework`` names the Defender product ``.net_framework``.
    folded = software_store.search_key(text)
    pairs: list[tuple[Any, str]] = [(soft.product_key, key), (software_store.search_column(soft.product_key), folded)]
    candidates: list[Any] = []
    for column, value in pairs:
        if not value:
            continue
        needle = _like_escape(value)
        candidates += [
            column == value,
            column.like(needle + " %", escape="\\"),
            column.like("% " + needle, escape="\\"),
            column.like("% " + needle + " %", escape="\\"),
        ]
    # The label without its leading words (``google chrome`` -> ``chrome``): a product stored behind
    # its publisher's name, bare or with its trailing qualifiers, is a candidate (#5411).
    words = key.split(" ")
    tails = [" ".join(words[start:]) for start in range(1, len(words))]
    behind_publisher = [
        clause
        for tail in tails
        for clause in (soft.product_key == tail, soft.product_key.like(_like_escape(tail) + " %", escape="\\"))
    ]
    # A platform suffix in an underscore key (``litellm_for_mac``, ``chrome_for_linux``): the spaced
    # form (``google chrome for linux``) is already read above; keys_match strips both (#5411).
    platform_keyed = [
        soft.product_key.like(_like_escape(name) + "\\_for\\_%", escape="\\") for name in [key, *tails] if name
    ]
    rows = (
        await db.execute(
            select(soft.id, soft.name, soft.vendor, soft.product_key, soft.name_key, soft.ecosystem, soft.purl)
            .where(*where, or_(soft.name_key == key, *candidates, *behind_publisher, *platform_keyed))
            .order_by(soft.name_key, soft.id)
            .limit(MAX_PRODUCT_CANDIDATES)
        )
    ).all()
    return [
        (sid, str(name or ""))
        for sid, name, row_vendor, product_key, name_key, row_ecosystem, row_purl in rows
        if (
            name_key == key
            or _product_named(
                key,
                folded,
                publisher_key(row_vendor),
                str(product_key or ""),
                package=bool(ecosystem or row_ecosystem or row_purl),
            )
        )
        and (packages or not _language_package(row_ecosystem, row_purl))
    ]


def _product_named(key: str, folded: str, vendor_key: str, product_key: str, *, package: bool) -> bool:
    """Whether a stored product is the name asked: as stored (#2748), or both in search form (#5408).

    #6720: the name of a *package* is never compared without its separators.
    """
    if product_key == key or keys_match(key, vendor_key, product_key, package=package):
        return True
    search_key = software_store.search_key
    return bool(folded) and keys_match(folded, search_key(vendor_key), search_key(product_key), package=package)


async def _similar_products(
    db: AsyncSession, organization_id: uuid.UUID, product: str, vendor: str
) -> list[dict[str, str]]:
    """The software a name merely contains (:func:`search_software`), named when nothing matched (#2748)."""
    if not product.strip():
        return []
    found = await software_store.list_software(
        db, organization_id, q=product.strip(), vendor=vendor.strip(), limit=MAX_SIMILAR
    )
    return [{"id": str(item["id"]), "name": str(item["name"])} for item in found.items]


def version_in_range(
    version: str,
    *,
    min_version: str = "",
    max_version: str = "",
    min_inclusive: bool = True,
    max_inclusive: bool = False,
) -> bool | None:
    """Whether *version* is within the bounds; ``None`` when a bound or the version is not comparable."""
    if min_version:
        cmp = compare_versions(version, min_version)
        if cmp is None:
            return None
        if cmp < 0 or (cmp == 0 and not min_inclusive):
            return False
    if max_version:
        cmp = compare_versions(version, max_version)
        if cmp is None:
            return None
        if cmp > 0 or (cmp == 0 and not max_inclusive):
            return False
    return True


async def find_assets_running(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    product: str = "",
    vendor: str = "",
    cpe: str = "",
    version: str = "",
    min_version: str = "",
    max_version: str = "",
    min_inclusive: bool = True,
    max_inclusive: bool = False,
    through_dependencies: bool = True,
    offset: object = 0,
    limit: object = DEFAULT_PAGE,
    **filters: Any,
) -> dict[str, Any]:
    """The assets running a software, optionally in a version range, directly or through a dependency.

    *filters* are the :func:`search_assets` filters (``internet_facing=["yes"]``,
    ``os_family=["windows"]``...), applied by PostgreSQL before the page, so "the internet-facing
    Windows hosts running X below Y" is one call. Each row carries the asset's criticality,
    internet_facing and os_family and the primary assets it supports (directly or through a group).

    The software is named by *product* (and *vendor*) or by a product-level *cpe*. *product*
    may be a software id; a name also matches the product behind its publisher and without
    the trailing architecture, locale and version qualifiers a device inventory writes
    (``Mozilla Thunderbird (x64 fr)``, ``Oracle VirtualBox 7.2.6``), the software matched
    named in ``products_matched``. A name that matches nothing answers the software it merely
    contains in ``similar_products``, so a naming miss never reads as "nobody runs it" (#2748), and the
    assets whose name carries it in ``assets_named``, *filters* left out (#7562).
    *version* is an exact version; *min_version* / *max_version* a range (``1.2 <= v < 1.4`` by default).
    Version comparison is semantic (``1.10`` > ``1.9``); a version that is not comparable
    (``unknown``, a build tag) is listed in ``uncomparable`` and never counted inside a range.
    With *through_dependencies*, an asset whose installed software needs a matching version
    (an SBOM dependency, transitive) is answered too, ``via`` naming what it runs.
    An operating system no software row names (``macOS``, ``cpe:2.3:o:apple:macos``) is read on
    the asset's ``os_family`` and ``os_version`` instead, each run's ``via`` being ``os_version``,
    and a zero then carries a ``warning`` naming the families the inventory holds (#4602).
    """
    if not (product.strip() or cpe.strip()):
        raise QueryError("name the software: product (and vendor), or a cpe")
    ver, soft = OrganizationSoftwareVersion, OrganizationSoftware
    size, start = _limit(limit), _offset(offset)
    where = [ver.organization_id == organization_id, soft.organization_id == organization_id]
    named: list[tuple[uuid.UUID, str]] = []
    bounds = {
        "version": version.strip(),
        "min_version": min_version.strip(),
        "max_version": max_version.strip(),
        "min_inclusive": min_inclusive,
        "max_inclusive": max_inclusive,
    }
    system = operating_system_named(product, vendor, cpe)
    if cpe.strip():
        where.append(soft.cpe == software_store.product_cpe(cpe.strip()))
    else:
        named = await _software_named(db, organization_id, product, vendor)
        if system is not None:
            # #4602: an operating system is held in the asset's os_family / os_version, not as software;
            # a software row is read only when it names that system itself (not Windows Terminal for Windows),
            # and never a language package named like it (the cargo crate ``windows``, #6011).
            systems = await _software_named(db, organization_id, product, vendor, packages=False)
            itself = [(sid, name) for sid, name in systems if operating_system_named(name, "", "") == system]
            if not itself:
                others = sorted({name for _sid, name in named})[:MAX_SIMILAR]
                return await _assets_on_system(db, organization_id, system, bounds, start, size, filters, others)
            named = itself
        if not named:
            return page(
                [],
                total=0,
                offset=start,
                limit=size,
                versions_matched=0,
                uncomparable=[],
                truncated=False,
                products_matched=[],
                similar_products=await _similar_products(db, organization_id, product, vendor),
                coverage=await _uncovered(db, organization_id),
                **await _assets_named(db, organization_id, product, vendor),
            )
        where.append(soft.id.in_([sid for sid, _name in named]))
    candidates = (
        await db.execute(
            select(ver.id, ver.version, soft.name)
            .join(soft, soft.id == ver.software_id)
            .where(*where)
            .order_by(ver.id)
            .limit(MAX_RANGE_VERSIONS + 1)
        )
    ).all()
    if not candidates and system is not None:
        return await _assets_on_system(db, organization_id, system, bounds, start, size, filters)
    truncated = len(candidates) > MAX_RANGE_VERSIONS
    candidates = candidates[:MAX_RANGE_VERSIONS]
    matched: list[uuid.UUID] = []
    uncomparable: list[str] = []
    above = above_bound(candidates, max_version.strip(), max_inclusive=max_inclusive)
    ranged = bool(min_version.strip() or max_version.strip())
    for version_id, value, _name in candidates:
        if version.strip():
            if compare_versions(value, version.strip()) == 0 or value == version.strip():
                matched.append(version_id)
            continue
        if not ranged:
            matched.append(version_id)
            continue
        inside = version_in_range(
            value,
            min_version=min_version.strip(),
            max_version=max_version.strip(),
            min_inclusive=min_inclusive,
            max_inclusive=max_inclusive,
        )
        if inside is None:
            uncomparable.append(value)
        elif inside:
            matched.append(version_id)
    extra: dict[str, Any] = {
        "versions_matched": len(matched),
        "uncomparable": sorted(set(uncomparable))[:50],
        "truncated": truncated,
    }
    if named:
        extra["products_matched"] = sorted({name for _sid, name in named})[:MAX_PRODUCTS_NAMED]
    elif not candidates:
        # #4605: a CPE no software carries is a coverage question too, never a bare 0.
        extra["coverage"] = await _uncovered(db, organization_id)
    if not matched:
        return page([], total=0, offset=start, limit=size, **extra)
    # Which matched version each reached version leads back to: the reverse dependency walk.
    reach: dict[uuid.UUID, uuid.UUID] = {v: v for v in matched}
    frontier = list(matched)
    dep = OrganizationSoftwareDependency
    while through_dependencies and frontier and len(reach) < MAX_WALK:
        edges = (
            await db.execute(
                select(dep.version_id, dep.depends_on_version_id).where(dep.depends_on_version_id.in_(frontier))
            )
        ).all()
        frontier = []
        for user, target in edges:
            if user not in reach:
                reach[user] = reach[target]
                frontier.append(user)
    inst = OrganizationAssetSoftware
    base = [inst.organization_id == organization_id, inst.software_version_id.in_(list(reach))]
    if above:
        # #4183: a Store package registration (raw_product a package identity) below the bound is
        # not counted when the same sync (the same last_seen) reports an install of the product
        # above the bound on the asset: the registration lags the install that runs. An install
        # below the bound always counts, a side-by-side older install included (review of #4189).
        tied = OrganizationAssetSoftware.__table__.alias("tied")
        install_above = (
            select(tied.c.id)
            .where(
                tied.c.organization_id == organization_id,
                tied.c.asset_id == inst.asset_id,
                tied.c.last_seen_at == inst.last_seen_at,
                tied.c.software_version_id.in_(above),
                ~tied.c.raw_product.regexp_match(PACKAGE_ID.pattern),
            )
            .exists()
        )
        base.append(~(inst.raw_product.regexp_match(PACKAGE_ID.pattern) & install_above))
    wanted = _filters(**filters)
    if wanted:
        matching = select(OrganizationAsset.id).where(*store._asset_where(organization_id, filters=wanted))
        base.append(inst.asset_id.in_(matching))
    if system is not None:
        # #6011: a software row never stands for the operating system of an asset that holds none
        # (a code repository, an identity, a SaaS tenant): its packages are not a host's system.
        no_system = select(OrganizationAsset.id).where(
            OrganizationAsset.organization_id == organization_id,
            store._field_value("category").in_(sorted(NO_OS_CATEGORIES)),
        )
        base.append(~inst.asset_id.in_(no_system))
    extra["filters"] = wanted
    total = (await db.execute(select(func.count(func.distinct(inst.asset_id))).where(*base))).scalar() or 0
    asset_ids = [
        row[0]
        for row in (
            await db.execute(
                select(inst.asset_id, func.min(OrganizationAsset.name_key).label("name_key"))
                .join(OrganizationAsset, OrganizationAsset.id == inst.asset_id)
                .where(*base)
                .group_by(inst.asset_id)
                .order_by("name_key", inst.asset_id)
                .offset(start)
                .limit(size)
            )
        ).all()
    ]
    rows = (
        await db.execute(
            select(inst, OrganizationAsset.name, OrganizationAsset.fields)
            .join(OrganizationAsset, OrganizationAsset.id == inst.asset_id)
            .where(*base, inst.asset_id.in_(asset_ids))
        )
    ).all()
    primary = await _primary_asset_keys(db, organization_id, asset_ids)
    by_asset: dict[uuid.UUID, dict[str, Any]] = {}
    for installed, name, fields in rows:
        entry = by_asset.setdefault(
            installed.asset_id,
            {
                "asset_id": str(installed.asset_id),
                "asset_name": name,
                **{field: _field_of(fields, field) for field in _RUNNING_ROW_FIELDS},
                "primary_assets": primary.get(installed.asset_id, []),
                "runs": [],
            },
        )
        direct = installed.software_version_id in matched
        entry["runs"].append(
            {
                "product": installed.product,
                "version": installed.version,
                "via": None if direct else f"{installed.product} {installed.version}",
            }
        )
    items = [by_asset[a] for a in asset_ids if a in by_asset]
    return page(items, total=int(total), offset=start, limit=size, **extra)


def above_bound(candidates: Sequence[Any], max_version: str, *, max_inclusive: bool = False) -> list[uuid.UUID]:
    """The version ids of *candidates* ``(id, version, name)`` above the *max_version* bound (pure, #4183).

    Empty without a bound; a version that cannot be compared is never above it.
    """
    if not max_version:
        return []
    out: list[uuid.UUID] = []
    for version_id, value, *_rest in candidates:
        cmp = compare_versions(str(value or ""), max_version)
        if cmp is not None and (cmp > 0 or (cmp == 0 and not max_inclusive)):
            out.append(version_id)
    return out


#: The asset fields each :func:`find_assets_running` row carries: what ranks an exposure.
_RUNNING_ROW_FIELDS: tuple[str, ...] = ("criticality", "internet_facing", "os_family")


def _field_of(fields: Any, name: str) -> Any:
    entry = (fields or {}).get(name) if isinstance(fields, Mapping) else None
    return entry.get("value") if isinstance(entry, Mapping) else None


operating_system_named = systems.of_product


def _system_clause(family: str) -> Any:
    """The assets whose ``os_family`` names *family*: one of its names, alone or followed by more words."""
    names = systems.every_name(family)
    column = func.lower(func.replace(store._field_value("os_family"), "_", " "))
    return or_(column.in_(sorted(names)), *(column.like(_like_escape(n) + " %", escape="\\") for n in sorted(names)))


async def _system_values(db: AsyncSession, organization_id: uuid.UUID, family: str) -> dict[str, int]:
    """The ``os_family`` values the assets of *family* hold, with their asset count, the most held first."""
    value, count = store._field_value("os_family"), func.count()
    rows = await db.execute(
        select(value, count)
        .where(*store._asset_where(organization_id), _system_clause(family))
        .group_by(value)
        .order_by(count.desc(), value)
    )
    return {str(held): int(assets) for held, assets in rows.all()}


async def _assets_on_system(
    db: AsyncSession,
    organization_id: uuid.UUID,
    family: str,
    bounds: Mapping[str, Any],
    start: int,
    size: int,
    filters: Mapping[str, Any],
    software_named: Sequence[str] = (),
) -> dict[str, Any]:
    """The assets whose ``os_family`` is *family*, *bounds* applied to their ``os_version`` (#4602).

    The versions are compared as :func:`find_assets_running` compares software versions; each row's
    run names ``os_version`` as its ``via``. A zero carries a ``warning`` and the families held.
    """
    wanted = _filters(**filters)
    where = [*store._asset_where(organization_id, filters=wanted), _system_clause(family)]
    os_version = store._field_value("os_version")
    exact, low, high = bounds.get("version", ""), bounds.get("min_version", ""), bounds.get("max_version", "")
    extra: dict[str, Any] = {
        "operating_system": family,
        "matched_on": "os_family",
        "products_matched": [],
        "filters": wanted,
    }
    if software_named:
        extra["similar_products"] = list(software_named)
    uncomparable: list[str] = []
    matched_values: list[str] = []
    truncated = False
    if exact or low or high:
        values = (
            (await db.execute(select(os_version).where(*where).group_by(os_version).limit(MAX_RANGE_VERSIONS + 1)))
            .scalars()
            .all()
        )
        truncated = len(values) > MAX_RANGE_VERSIONS
        for value in [str(v) for v in values[:MAX_RANGE_VERSIONS] if str(v or "").strip()]:
            # The release before a parenthesised build (``27.2.1 (26B131)``) is what a CVE range names.
            release = value.split("(", 1)[0].strip() or value
            if exact:
                if value == exact or compare_versions(release, exact) == 0:
                    matched_values.append(value)
                continue
            inside = version_in_range(
                release,
                min_version=low,
                max_version=high,
                min_inclusive=bool(bounds.get("min_inclusive", True)),
                max_inclusive=bool(bounds.get("max_inclusive", False)),
            )
            if inside is None:
                uncomparable.append(value)
            elif inside:
                matched_values.append(value)
        where.append(os_version.in_(matched_values))
        extra["versions_matched"] = len(matched_values)
    extra["uncomparable"] = sorted(set(uncomparable))[:50]
    extra["truncated"] = truncated
    total = int((await db.execute(select(func.count(OrganizationAsset.id)).where(*where))).scalar() or 0)
    if not total:
        held = (await store.held_values(db, organization_id, {"os_family": [family]})).get("os_family", [])
        extra["held_os_families"] = held
        extra["warning"] = (
            f"No asset runs {family} in the range asked. Operating systems are held in the assets' "
            "os_family / os_version, not as software; held_os_families lists the families the "
            "inventory holds; search_assets(os_family=...) reads them."
        )
        extra.setdefault("versions_matched", 0)
        return page([], total=0, offset=start, limit=size, **extra)
    rows = (
        await db.execute(
            select(OrganizationAsset.id, OrganizationAsset.name, OrganizationAsset.fields)
            .where(*where)
            .order_by(OrganizationAsset.name_key, OrganizationAsset.id)
            .offset(start)
            .limit(size)
        )
    ).all()
    primary = await _primary_asset_keys(db, organization_id, [row[0] for row in rows])
    items = [
        {
            "asset_id": str(asset_id),
            "asset_name": name,
            **{field: _field_of(fields, field) for field in _RUNNING_ROW_FIELDS},
            "primary_assets": primary.get(asset_id, []),
            "runs": [
                {
                    "product": _field_of(fields, "os_family") or family,
                    "version": _field_of(fields, "os_version"),
                    "via": "os_version",
                }
            ],
        }
        for asset_id, name, fields in rows
    ]
    return page(items, total=total, offset=start, limit=size, **extra)


async def _primary_asset_keys(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """The primary assets each asset of a page supports, directly or through a group, in ONE statement."""
    if not asset_ids:
        return {}
    rec, link, member = OrganizationAssetRecord, OrganizationPrimaryAssetLink, OrganizationAssetGroupMember
    live = [link.organization_id == organization_id, link.removed.is_(False), rec.asset_id.in_(list(asset_ids))]
    direct = (
        select(rec.asset_id, link.primary_asset_key).select_from(link).join(rec, rec.id == link.record_id).where(*live)
    )
    grouped = (
        select(rec.asset_id, link.primary_asset_key)
        .select_from(link)
        .join(member, member.group_id == link.group_id)
        .join(rec, rec.id == member.record_id)
        .where(*live)
    )
    out: dict[uuid.UUID, set[str]] = {}
    for asset_id, key in (await db.execute(direct.union(grouped))).all():
        out.setdefault(asset_id, set()).add(str(key))
    return {asset_id: sorted(keys) for asset_id, keys in out.items()}


# ── Aggregations, groups, primary assets, changes ─────────────────────────


async def aggregate_inventory(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    entity: str = "assets",
    group_by: str = "category",
    query: str = "",
    unseen_for_days: int | None = None,
    now: datetime | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Counts of assets (or software) per value of one field, computed by PostgreSQL.

    ``last_seen_age`` buckets the assets by the days since their newest sighting by any source
    (``never``: no source dated one). *unseen_for_days* keeps the assets no source has seen for
    that many days, never-seen included: the stale assets.
    """
    entity = (entity or "assets").strip().lower()
    field = (group_by or "").strip().lower()
    at = now or datetime.now(UTC)
    if entity == "software":
        if field not in SOFTWARE_GROUP_FIELDS:
            raise QueryError(f"software group_by is one of: {', '.join(SOFTWARE_GROUP_FIELDS)}")
        soft = OrganizationSoftware
        column = getattr(soft, field)
        where = [soft.organization_id == organization_id]
        if query.strip():
            where.append(soft.name_key.contains(_key(query)))
        rows = (
            await db.execute(
                select(column, func.count()).where(*where).group_by(column).order_by(func.count().desc(), column)
            )
        ).all()
        return _buckets(rows, entity, field)
    if entity != "assets":
        raise QueryError("entity is assets or software")
    if field not in ASSET_GROUP_FIELDS:
        raise QueryError(f"assets group_by is one of: {', '.join(ASSET_GROUP_FIELDS)}")
    where = store._asset_where(organization_id, q=str(query or ""), filters=_filters(**filters))
    if unseen_for_days is not None:
        try:
            days = int(unseen_for_days)
        except (TypeError, ValueError):
            raise QueryError("unseen_for_days is a whole number of days") from None
        if days < 0:
            raise QueryError("unseen_for_days is 0 or more")
        where.append(OrganizationAsset.id.not_in(_seen_since(organization_id, at - timedelta(days=days))))
    if field == "last_seen_age":
        newest = _newest_sighting(organization_id)
        bucket = _age_bucket(newest.c.seen, at)
        rows = (
            await db.execute(
                select(bucket, func.count())
                .select_from(OrganizationAsset)
                .outerjoin(newest, newest.c.asset_id == OrganizationAsset.id)
                .where(*where)
                .group_by(bucket)
            )
        ).all()
        order = [label for label, _ in LAST_SEEN_AGE_BUCKETS] + [LAST_SEEN_OLDER, LAST_SEEN_NEVER]
        counted = {str(v): int(c) for v, c in rows}
        return _buckets([(b, counted[b]) for b in order if b in counted], entity, field)
    if field == "source":
        rec = OrganizationAssetRecord
        rows = (
            await db.execute(
                select(rec.source, func.count(func.distinct(rec.asset_id)))
                .join(OrganizationAsset, OrganizationAsset.id == rec.asset_id)
                .where(*where)
                .group_by(rec.source)
                .order_by(func.count(func.distinct(rec.asset_id)).desc(), rec.source)
            )
        ).all()
        # One asset merged from several sources sits in one bucket per source: the
        # total is the distinct asset count, never the bucket sum.
        distinct = (
            await db.execute(
                select(func.count(func.distinct(rec.asset_id)))
                .join(OrganizationAsset, OrganizationAsset.id == rec.asset_id)
                .where(*where)
            )
        ).scalar() or 0
        return _buckets(rows, entity, field, distinct_total=int(distinct))
    if field == "name_key":
        name = OrganizationAsset.name_key
        rows = (
            await db.execute(
                select(name, func.count())
                .select_from(OrganizationAsset)
                .where(*where)
                .group_by(name)
                .order_by(func.count().desc(), name)
            )
        ).all()
        out = _buckets(rows, entity, field)
        out["shared_names"] = sum(1 for _v, c in rows if int(c) > 1)
        return out
    else:
        value = func.coalesce(store._field_value(field), "")
        rows = (
            await db.execute(
                select(value, func.count())
                .select_from(OrganizationAsset)
                .where(*where)
                .group_by(value)
                .order_by(func.count().desc(), value)
            )
        ).all()
    out = _buckets(rows, entity, field)
    if field == "category":
        # #4605: a category with no asset is listed, never omitted: "0 assets" vs "not covered".
        listed = {str(b["value"]).lower() for b in out["buckets"]}
        out["uncovered"] = [
            {k: block[k] for k in ("category", "covered_by", "sources_that_would")}
            for block in await category_coverage(db, organization_id)
            if block["category"] not in listed and block["category"] != "generic_asset"
        ]
        out["coverage_note"] = f"an uncovered category holds no asset: {COVERAGE_NOTE}"
    return out


def _seen_since(organization_id: uuid.UUID, cutoff: datetime) -> Any:
    """The assets one of whose sources saw them at or after *cutoff*."""
    src = OrganizationAssetSource
    return select(src.asset_id).where(src.organization_id == organization_id, src.last_seen_at >= cutoff)


def _newest_sighting(organization_id: uuid.UUID) -> Any:
    """Per asset, the newest ``last_seen_at`` of its sources (a subquery: ``asset_id``, ``seen``)."""
    src = OrganizationAssetSource
    return (
        select(src.asset_id.label("asset_id"), func.max(src.last_seen_at).label("seen"))
        .where(src.organization_id == organization_id)
        .group_by(src.asset_id)
        .subquery()
    )


def _age_bucket(seen: Any, at: datetime) -> Any:
    """The ``last_seen_age`` bucket of a sighting column, as a SQL CASE."""
    whens = [(seen.is_(None), LAST_SEEN_NEVER)]
    whens += [(seen >= at - timedelta(days=days), label) for label, days in LAST_SEEN_AGE_BUCKETS]
    return case(*whens, else_=LAST_SEEN_OLDER)


#: The fields ``get_inventory_summary`` breaks the assets down by (#5424).
SUMMARY_FIELDS: tuple[str, ...] = ("category", "criticality", "internet_facing")


async def asset_breakdowns(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, dict[str, int]]:
    """Distinct assets per value of :data:`SUMMARY_FIELDS` (#5424).

    Counted on the merged assets as :func:`aggregate_inventory` counts them: an asset several
    sources hold counts once, so each breakdown sums to the asset total. The record facets
    (one per source record) are ``asset_records.counts``.
    """
    out: dict[str, dict[str, int]] = {}
    for field in SUMMARY_FIELDS:
        value = func.coalesce(store._field_value(field), "")
        rows = (
            await db.execute(
                select(value, func.count())
                .select_from(OrganizationAsset)
                .where(OrganizationAsset.organization_id == organization_id)
                .group_by(value)
            )
        ).all()
        out[field] = {str(v) if v not in (None, "") else "(not set)": int(n) for v, n in rows}
    return out


def _buckets(rows: Sequence[Any], entity: str, field: str, *, distinct_total: int | None = None) -> dict[str, Any]:
    """The bucket page; ``distinct_total`` marks a multi-valued field, whose buckets overlap."""
    kept = [{"value": str(v) if v not in (None, "") else "(not set)", "count": int(c)} for v, c in rows]
    other = sum(int(str(b["count"])) for b in kept[MAX_BUCKETS:])
    bucket_sum = sum(int(c) for _, c in rows)
    out: dict[str, Any] = {
        "entity": entity,
        "group_by": field,
        "buckets": kept[:MAX_BUCKETS],
        "other": other,
        "total": bucket_sum if distinct_total is None else distinct_total,
    }
    if distinct_total is not None:
        out["bucket_sum"] = bucket_sum
        out["multi_valued"] = True
    return out


async def list_asset_groups(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    query: str = "",
    offset: object = 0,
    limit: object = DEFAULT_PAGE,
) -> dict[str, Any]:
    """The asset groups with their member counts, by name, one SQL page."""
    grp, member = OrganizationAssetGroup, OrganizationAssetGroupMember
    size, start = _limit(limit), _offset(offset)
    where = [grp.organization_id == organization_id]
    if query.strip():
        where.append(grp.name_key.contains(_key(query)))
    total = (await db.execute(select(func.count()).select_from(grp).where(*where))).scalar() or 0
    counts = select(member.group_id, func.count().label("members")).group_by(member.group_id).subquery()
    rows = (
        await db.execute(
            select(grp.id, grp.name, grp.source, grp.external_id, func.coalesce(counts.c.members, 0))
            .outerjoin(counts, counts.c.group_id == grp.id)
            .where(*where)
            .order_by(grp.name_key, grp.id)
            .offset(start)
            .limit(size)
        )
    ).all()
    # source_id: the id the source module's own tools take (an OpenAEV asset_group_id), never ``id`` (#2714).
    items = [
        {
            "id": str(gid),
            "name": str(name),
            "source": str(source),
            "source_id": str(external_id),
            "members": int(members),
        }
        for gid, name, source, external_id, members in rows
    ]
    return page(items, total=int(total), offset=start, limit=size)


def _sources(raw: object) -> list[str]:
    """A primary asset's ``sources`` column read as text (JSON list), ``[]`` when none or unreadable."""
    try:
        value = json.loads(str(raw)) if raw else []
    except ValueError:
        return []
    return [str(s) for s in value if str(s or "").strip()] if isinstance(value, list) else []


async def list_primary_assets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    query: str = "",
    offset: object = 0,
    limit: object = DEFAULT_PAGE,
) -> dict[str, Any]:
    """The primary assets the inventory supports, with their sources and link counts, one SQL page.

    ``sources`` lists every source holding a record of the primary asset (#5263: typed, an import
    or a sync of any platform), empty for a link whose primary asset no row names.
    """
    link = OrganizationPrimaryAssetLink
    asset = InventoryPrimaryAsset
    size, start = _limit(limit), _offset(offset)
    where = [link.organization_id == organization_id, link.removed.is_(False)]
    if query.strip():
        where.append(link.primary_asset_key.contains(_key(query)))
    total = (await db.execute(select(func.count(func.distinct(link.primary_asset_key))).where(*where))).scalar() or 0
    rows = (
        await db.execute(
            select(
                link.primary_asset_key,
                func.count(link.record_id),
                func.count(link.group_id),
                func.max(cast(asset.sources, String)),
            )
            .outerjoin(
                asset,
                (asset.organization_id == link.organization_id) & (asset.name_key == link.primary_asset_key),
            )
            .where(*where)
            .group_by(link.primary_asset_key)
            .order_by(link.primary_asset_key)
            .offset(start)
            .limit(size)
        )
    ).all()
    items = [
        {"primary_asset": str(key), "sources": _sources(sources), "records": int(records), "groups": int(groups)}
        for key, records, groups, sources in rows
    ]
    return page(items, total=int(total), offset=start, limit=size)


async def list_inventory_changes(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    since: str = "",
    before_id: object = None,
    limit: object = DEFAULT_PAGE,
) -> dict[str, Any]:
    """The inventory change log, newest first; page with ``before_id`` (the last id read)."""
    from app.services.inventory import asset_records as records

    when: datetime | None = None
    if str(since or "").strip():
        try:
            when = datetime.fromisoformat(str(since).strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise QueryError("since is an ISO 8601 date or time, e.g. 2026-11-20 or 2026-11-20T08:00:00Z") from exc
    cursor: int | None = None
    if before_id not in (None, ""):
        try:
            cursor = int(str(before_id))
        except ValueError as exc:
            raise QueryError("before_id is the id of the last change read") from exc
    size = _limit(limit)
    rows = await records.changes(db, organization_id, since=when, before_id=cursor, limit=size)
    return {
        "items": rows,
        "limit": size,
        "next_before_id": rows[-1]["id"] if len(rows) == size else None,
    }


# ── Sizes, rendering ──────────────────────────────────────────────────────


async def inventory_sizes(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, int]:
    """How many assets, software, asset groups and primary assets the inventory holds (four counts)."""
    link = OrganizationPrimaryAssetLink

    async def _count(stmt: Any) -> int:
        return int((await db.execute(stmt)).scalar() or 0)

    return {
        "assets": await _count(
            select(func.count())
            .select_from(OrganizationAsset)
            .where(OrganizationAsset.organization_id == organization_id)
        ),
        "software": await _count(
            select(func.count())
            .select_from(OrganizationSoftware)
            .where(OrganizationSoftware.organization_id == organization_id)
        ),
        "asset_groups": await _count(
            select(func.count())
            .select_from(OrganizationAssetGroup)
            .where(OrganizationAssetGroup.organization_id == organization_id)
        ),
        "primary_assets": await _count(
            select(func.count(func.distinct(link.primary_asset_key))).where(
                link.organization_id == organization_id, link.removed.is_(False)
            )
        ),
    }


def render(answer: Mapping[str, Any] | None, *, what: str) -> str:
    """An answer as an agent reads it: a one-line head, the data quarantined, the next call when paged."""
    from app.services.content_safety import wrap_untrusted

    if answer is None:
        return f"No {what} found. Search first (search_assets / search_software) and pass an id it answers."
    head = what
    if "total" in answer and "items" in answer:
        shown = len(answer["items"])
        start = int(answer.get("offset") or 0)
        head = (
            f"{what}: {answer['total']} matching, rows {start + 1}-{start + shown}" if shown else f"{what}: 0 matching"
        )
        nxt = answer.get("next_offset")
        head += f"; next page: offset={nxt}." if nxt is not None else "; end of the results."
    return "\n".join(
        [head, wrap_untrusted(json.dumps(answer, ensure_ascii=False, default=str), "organization inventory")]
    )
