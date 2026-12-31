# SPDX-License-Identifier: Apache-2.0

"""OpenCRQ supporting assets as an inventory ``assets`` source (#4193), read-only.

OpenCRQ rates the criticality of its supporting assets (the technical layer under its primary
assets). Before #4193 that rating never reached XTM One: OpenCRQ fed the ``primary_assets``
section only, so ``DEFAULT_PRECEDENCE["criticality"]`` ranked first a source that never wrote
an asset record. This module reads the tenant's supporting assets
(``supportingAssets.listSupportingAssets``, every page) and maps each one to an ``AssetEntry``
with ``source="opencrq"`` and ``external_id`` the supporting asset id, so the identity merge
folds it into the OpenAEV, Intune, Defender or GitHub record of the same thing and its
criticality wins where the precedence says so (``unknown`` never wins). An asset with a higher
criticality derived from the primary assets it serves reads that one, marked derived (#7321).

The list row carries no identity property (hostname, device id, cloud resource id): the
detail (``supportingAssets.getSupportingAsset``) is read for EVERY kept asset, the most
critical first (#5458). Before #5458 only the first 500 were read: on a tenant of 3,639
supporting assets the others stood on their name alone (``apac-au-worker-028``), which never
equals the FQDN-derived hostname another source holds (``worker-028.apac-au.example.io``), so
the same host stayed two inventory assets. The mapping is pure (no I/O) and tested on recorded
tRPC rows. Nothing is ever written to OpenCRQ.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.services.organization.profile import ASSET_CATEGORIES, ASSET_SUBCATEGORIES, CRITICALITY_DERIVED

from ._common import _trpc, derived_origin, retained_criticality

logger = logging.getLogger(__name__)

#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("tenant_id", "search", "category", "subcategory", "min_criticality")

#: OpenCRQ criticality, lowest first; ``min_criticality`` keeps a level and everything above it.
LEVELS: tuple[str, ...] = ("low", "medium", "high", "very_high")

#: Supporting assets read per list page, and pages read at most (a large tenant read whole, #3923).
PAGE_SIZE = 500

MAX_PAGES = 200

#: Details read at once (every kept asset's detail is read, #5458).
DETAIL_CONCURRENCY = 16

#: Primary assets named behind a derived criticality; the row counts them all.
MAX_ORIGINS = 20

#: OpenCRQ exposure -> ``internet_facing``.
EXPOSURE: dict[str, str] = {"internet_facing": "yes", "internal": "no"}


@dataclass
class AssetsRead:
    """What the read answered: the mapped rows, the tenant's count, the error that stopped it."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    total: int | None = None
    truncated: bool = False
    error: str | None = None
    #: Assets whose detail was read (their identity properties are on the row).
    detailed: int = 0


def _text(value: Any, cap: int = 200) -> str:
    return str(value or "").strip()[:cap]


def _texts(value: Any, cap: int = 10) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(t for t in (_text(v, 255) for v in value) if t))[:cap]


def _properties(detail: Mapping[str, Any] | None) -> dict[str, Any]:
    """The detail's properties, a person's typed ones over the observed ones (OpenCRQ's own order)."""
    if not isinstance(detail, Mapping):
        return {}
    observed = detail.get("properties") if isinstance(detail.get("properties"), Mapping) else {}
    manual = detail.get("manualProperties") if isinstance(detail.get("manualProperties"), Mapping) else {}
    merged = dict(observed or {})
    for key, value in (manual or {}).items():
        if value not in (None, "", []):
            merged[key] = value
    return merged


def _retained(item: Mapping[str, Any]) -> str:
    return retained_criticality(item.get("criticality"), item.get("derivedCriticality"))[0]


def criticality_kept(criticality: str, min_level: str) -> bool:
    """Whether *criticality* passes ``min_criticality`` (empty: every asset, ``unknown`` included)."""
    if not min_level or min_level not in LEVELS:
        return True
    return criticality in LEVELS and LEVELS.index(criticality) >= LEVELS.index(min_level)


def _is_xtm_one(source: Mapping[str, Any]) -> bool:
    """Whether a source of a supporting asset is XTM One's own push: OpenCRQ keys it ``xtm_one:<asset id>``."""
    return _text(source.get("origin")) == "xtm_one" or _text(source.get("sourceAssetId")).startswith("xtm_one:")


def own_sightings(asset: Mapping[str, Any]) -> tuple[str, str]:
    """When OpenCRQ's own sources first and last saw *asset*, ISO 8601, ``""`` when none says (#7460).

    The asset's own dates also count what XTM One pushed: read back, that date would be a sighting nobody made and
    keep a gone asset alive. So they are read from the sources other than XTM One's, and from the asset only when
    the answer lists no source.
    """
    from app.services.inventory.asset_identity import seen_span

    listed = [s for s in asset.get("sources") or [] if isinstance(s, Mapping)]
    reports = [s for s in listed if not _is_xtm_one(s)] if listed else [asset]
    first, last = seen_span((s.get("firstSeenAt"), s.get("lastSeenAt")) for s in reports)
    return first.isoformat() if first else "", last.isoformat() if last else ""


def supporting_asset_row(item: Mapping[str, Any], detail: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """One OpenCRQ supporting asset as an ``assets`` row (an ``AssetEntry`` payload); ``None`` when unnamed.

    The category and subcategory are OpenCRQ's own ids (XTM One's taxonomy is OpenCRQ's, s.3 of
    dev-docs/asset-model.md); an id outside it reads ``generic_asset`` with no subcategory. The
    criticality is the one OpenCRQ shows, with its origin when derived. The identity keys come from
    the detail when it was read.
    """
    asset_id = _text(item.get("id"))
    source = {**dict(item), **dict(detail or {})}
    name = _text(source.get("name")) or _text(source.get("derivedName"))
    if not asset_id or not name:
        return None
    category = _text(source.get("categoryId")).lower()
    if category not in ASSET_CATEGORIES:
        category = "generic_asset"
    subcategory = _text(source.get("subcategoryId")).lower()
    if ASSET_SUBCATEGORIES.get(subcategory) != category:
        subcategory = ""
    derived = source.get("derivedCriticality")
    criticality, is_derived = retained_criticality(source.get("criticality"), derived)
    owner = source.get("owner") if isinstance(source.get("owner"), Mapping) else {}
    raw_groups = source.get("groups")
    groups: list[Any] = raw_groups if isinstance(raw_groups, list) else []
    first_seen, last_seen = own_sightings(source)
    row: dict[str, Any] = {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "criticality": criticality,
        "internet_facing": EXPOSURE.get(_text(source.get("exposure")).lower(), "unknown"),
        # OpenCRQ's owner is its asset owner (#5583); a name XTM One pushed there never becomes a CTEM owner suggestion.
        "asset_owner": _text((owner or {}).get("name")) or _text(source.get("linkedPerson")),
        "tags": list(
            dict.fromkeys(_text(g.get("name"), 100) for g in groups if isinstance(g, Mapping) and g.get("name"))
        )[:50],
        "source": "opencrq",
        "external_id": asset_id,
        "first_seen": first_seen,
        "last_seen": last_seen,
    }
    if is_derived:
        criterion, primary_assets = derived_origin(derived)
        row[CRITICALITY_DERIVED] = {
            "declared": retained_criticality(source.get("criticality"), None)[0],
            "criterion": criterion[:40],
            "primary_assets": [_text(name) for name in primary_assets[:MAX_ORIGINS]],
            "primary_assets_total": len(primary_assets),
        }
    url = _text(source.get("url"), 500)
    if url.lower().startswith(("http://", "https://")):
        row["url"] = url
    props = _properties(detail)
    hostname = _text(props.get("hostname"), 255)
    if hostname:
        row["hostname"] = hostname
        if "." in hostname.strip("."):
            row["fqdn"] = hostname
    for key, target, cap in (
        ("directoryDeviceId", "device_id", 200),
        ("cloudResourceId", "cloud_resource_id", 300),
    ):
        value = _text(props.get(key), cap)
        if value:
            row[target] = value
    if mac := _texts(props.get("macAddresses")):
        row["mac"] = mac
    if ip := _texts(props.get("ipAddresses")):
        row["ip"] = ip
    return row


def list_input(filters: Mapping[str, Any], page: int) -> dict[str, Any]:
    """The ``listSupportingAssets`` input of one page: the search and the first category filtered server side."""
    payload: dict[str, Any] = {"page": page, "limit": PAGE_SIZE, "sortDesc": False}
    if search := _text(filters.get("search")):
        payload["search"] = search
    categories = _values(filters, "category")
    if len(categories) == 1:
        payload["categoryId"] = categories[0].lower()
    return payload


def _values(filters: Mapping[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    if raw in (None, ""):
        return []
    items = raw if isinstance(raw, list) else [raw]
    return [str(v).strip() for v in items if str(v).strip()]


def kept(item: Mapping[str, Any], filters: Mapping[str, Any]) -> bool:
    """Whether a list row passes the category, subcategory and minimum criticality filters (client side)."""
    categories = {c.lower() for c in _values(filters, "category")}
    if categories and _text(item.get("categoryId")).lower() not in categories:
        return False
    subcategories = {s.lower() for s in _values(filters, "subcategory")}
    if subcategories and _text(item.get("subcategoryId")).lower() not in subcategories:
        return False
    return criticality_kept(_retained(item), _text(filters.get("min_criticality")).lower())


def detail_order(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """The ids whose detail is read: every one, the most critical first (#5458: none is left without its keys)."""
    rank = {level: i for i, level in enumerate(reversed(LEVELS))}
    ordered = sorted(
        (i for i in items if _text(i.get("id"))),
        key=lambda i: (rank.get(_retained(i), len(LEVELS)), _text(i.get("id"))),
    )
    return list(dict.fromkeys(_text(i.get("id")) for i in ordered))


async def read_detail(base_url: str, headers: Any, tenant: str, asset_id: str) -> tuple[Any, str | None]:
    """One supporting asset with its identity properties, as OpenCRQ answers it."""
    return await _trpc(
        base_url,
        headers,
        "supportingAssets.getSupportingAsset",
        "get supporting asset",
        input={"id": asset_id},
        tenant_id=tenant,
    )


async def read_assets(base_url: str, headers: Any, tenant: str, filters: Mapping[str, Any]) -> AssetsRead:
    """The tenant's supporting assets as ``assets`` rows, every page, every detail (#5458)."""
    read = AssetsRead()
    items: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        result, err = await _trpc(
            base_url,
            headers,
            "supportingAssets.listSupportingAssets",
            "list supporting assets",
            input=list_input(filters, page),
            tenant_id=tenant,
        )
        if err:
            read.error = err
            return read
        data = result if isinstance(result, Mapping) else {}
        batch = [i for i in (data.get("items") or []) if isinstance(i, dict)]
        if read.total is None and isinstance(data.get("total"), int):
            read.total = data["total"]
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
    else:
        read.truncated = True
    items = [i for i in items if kept(i, filters)]
    semaphore = asyncio.Semaphore(DETAIL_CONCURRENCY)

    async def one(asset_id: str) -> tuple[str, dict[str, Any] | None]:
        async with semaphore:
            detail, err = await read_detail(base_url, headers, tenant, asset_id)
        if err or not isinstance(detail, dict):
            logger.info("Organization import: OpenCRQ supporting asset %s detail unread: %s", asset_id, err)
            return asset_id, None
        return asset_id, detail

    details = dict(await asyncio.gather(*(one(i) for i in detail_order(items))))
    read.detailed = sum(1 for d in details.values() if d)
    for item in items:
        row = supporting_asset_row(item, details.get(_text(item.get("id"))))
        if row:
            read.rows.append(row)
    return read


#: Links read at most per sync.
MAX_LINKS = 5000


async def _read_links(
    base_url: str, headers: Any, tenant: str, primary_ids: list[str]
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """``(links, error, complete)``: *complete* is False when the read stopped at :data:`MAX_LINKS`."""
    links: list[dict[str, Any]] = []
    for index, primary_id in enumerate(primary_ids):
        items, err = await _trpc(
            base_url,
            headers,
            "assetDependencies.getSupportToPrimaryLinksByPrimaryAssetId",
            "list primary asset links",
            input={"primaryAssetId": primary_id},
            tenant_id=tenant,
        )
        if err:
            return links, err, False
        for item in items or []:
            if isinstance(item, dict):
                links.append({**item, "primaryAssetId": item.get("primaryAssetId") or primary_id})
        if len(links) > MAX_LINKS or (len(links) == MAX_LINKS and index < len(primary_ids) - 1):
            return links[:MAX_LINKS], None, False
    return links, None, True
