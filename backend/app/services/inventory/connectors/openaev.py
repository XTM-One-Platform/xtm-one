# SPDX-License-Identifier: Apache-2.0

"""OpenAEV as an inventory source: its assets, AI targets, asset groups and security platforms (#11780, #6761).

Read with the administrator's own token. An asset keeps its own category, subcategory and criticality
(#11781); a platform an import cannot read says why, never a guess.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, failure
from app.services.inventory.connectors.microsoft import os_family
from app.services.inventory.connectors.reading import (
    READ_ALL,
    FilterOptions,
    ReadResult,
    SourceReader,
    SourceStatus,
    batch_taxonomy,
    chosen,
    lower_text,
    option,
    source_filters,
    taxonomy_options,
    token_status,
)
from app.services.organization.profile import (
    ASSET_CRITICALITIES,
    ASSET_SUBCATEGORIES,
    ASSET_TAXONOMY,
    AssetEntry,
    AssetGroupEntry,
    SoftwareEntry,
)

logger = logging.getLogger(__name__)

#: OpenAEV endpoint platforms (the values of ``endpoint_platform``).
OPENAEV_PLATFORMS: tuple[str, ...] = (
    "Linux",
    "Windows",
    "MacOS",
    "iOS",
    "Android",
    "Container",
    "Service",
    "Generic",
    "Internal",
    "Unknown",
)


def _yes_no(value: Any) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "unknown"


#: OpenAEV ``endpoint_platform`` (lower-cased) -> the (category, subcategory) it stands for when the
#: endpoint names no subcategory of its own: a Windows or macOS endpoint is a workstation a person
#: uses (always reachable, :mod:`app.services.asset_reachability` rule 2), a Linux one a server.
PLATFORM_TAXONOMY: dict[str, tuple[str, str]] = {
    "windows": ("host", "workstation"),
    "macos": ("host", "workstation"),
    "linux": ("host", "server"),
    "ios": ("mobile_device", "smartphone"),
    "android": ("mobile_device", "smartphone"),
    "container": ("container_workload", "container"),
}


def openaev_asset_taxonomy(asset: dict[str, Any], batch_type: str = "") -> tuple[str, str]:
    """The (category, subcategory) of an OpenAEV asset: the batch's pick, else its own, lower-cased.

    An endpoint without a subcategory of its own takes the one its platform
    names (:data:`PLATFORM_TAXONOMY`) when that fits its category, so a
    Windows host is recognised as a user endpoint.
    """
    picked = batch_taxonomy(batch_type) if batch_type else None
    if picked:
        return picked
    category = str(asset.get("asset_category") or "").strip().lower()
    subcategory = str(asset.get("asset_subcategory") or "").strip().lower()
    from_platform = PLATFORM_TAXONOMY.get(str(asset.get("endpoint_platform") or "").strip().lower())
    if category in ASSET_TAXONOMY:
        if ASSET_SUBCATEGORIES.get(subcategory) == category:
            return category, subcategory
        return category, from_platform[1] if from_platform and from_platform[0] == category else ""
    if from_platform:
        return from_platform
    if asset.get("endpoint_platform"):
        return "host", ""
    return "generic_asset", ""


def openaev_asset(asset: dict[str, Any], batch_type: str = "") -> AssetEntry | None:
    """An OpenAEV asset (endpoint) as an ``assets_exposure`` row, or ``None`` without a name or id."""
    from app.services.xtm_one_authorship import OPENAEV, is_xtm_one_authored

    name = str(asset.get("asset_name") or "").strip()
    asset_id = str(asset.get("asset_id") or "").strip()
    if not name or not asset_id:
        return None
    if is_xtm_one_authored(asset, OPENAEV):
        return None  # #4641: an asset XTM One pushed to OpenAEV is never imported back
    category, subcategory = openaev_asset_taxonomy(asset, batch_type)
    criticality = str(asset.get("asset_criticality") or "").strip().lower()
    status = str(asset.get("asset_status") or "").strip().lower()
    return AssetEntry(
        name=name[:200],
        category=category,  # type: ignore[arg-type]
        subcategory=subcategory,
        criticality=criticality if criticality in ASSET_CRITICALITIES else "unknown",  # type: ignore[arg-type]
        internet_facing=_yes_no(asset.get("asset_internet_facing")),  # type: ignore[arg-type]
        source="openaev",
        external_id=asset_id[:200],
        # The hostname the agent reports (``asset_hostname``), an identity key beside the name.
        hostname=str(asset.get("asset_hostname") or "").strip()[:255],
        # #6627: the machine id of the EDR record a collector created it from, a link and never an identity key.
        edr_reference=str(asset.get("asset_external_reference") or "").strip()[:200],
        # Its addresses: the MACs a strong key, the IPs a weak one (possible matches only).
        mac=_openaev_list(asset.get("asset_mac_addresses")),
        # #4027: an agentless asset (a DNS-enumerated web application) may carry only the address
        # OpenAEV last saw it on; that one stands in when ``asset_ips`` is empty.
        ip=_openaev_list(asset.get("asset_ips")) or _openaev_list(asset.get("asset_seen_ip")),
        # The platform as an OS family named as the Microsoft sources name it (``Windows``, ``macOS``).
        os_family=openaev_os_family(asset.get("endpoint_platform")),
        last_seen=openaev_last_seen(asset.get("asset_last_seen")),
        status=status if status in OPENAEV_ASSET_STATUSES else "",  # type: ignore[arg-type]
        # #4186: the lifecycle a collector states (an archived or removed repository) as an inventory tag.
        tags=openaev_lifecycle_tags(asset),
        **openaev_ai_target_fields(asset) if category == "ai_target" else {},
    )


#: The lifecycle values (lower-cased) a collector's ``<prefix>_state`` metadata or ``<prefix>-state:`` tag
#: states, as the inventory lifecycle tag (``ctem_case_asset_retire.LIFECYCLE_TAGS``).
_OPENAEV_LIFECYCLE_STATES: dict[str, str] = {
    "archived": "archived",
    "deleted": "retired",
    "removed": "retired",
    "retired": "retired",
    "decommissioned": "decommissioned",
}


def openaev_lifecycle_tags(asset: dict[str, Any]) -> list[str]:
    """The inventory lifecycle tags an OpenAEV asset states through its collector (#4186), ``[]`` when none.

    Read from ``asset_metadata`` (the map collectors write: ``github_archived: true``,
    ``github_state: archived | deleted``, ``github_end_date``; any ``<prefix>_archived``,
    ``<prefix>_state`` or ``<prefix>_end_date``) and from tag names of the form
    ``<prefix>-state:<value>`` when the asset carries names rather than tag ids. An end date or a
    deleted state retires the asset; an archive archives it. A value in the future is not an end.
    """
    found: list[str] = []
    raw = asset.get("asset_metadata")
    metadata: dict[str, Any] = raw if isinstance(raw, dict) else {}
    now = datetime.now(UTC)
    for key, value in metadata.items():
        name = str(key).strip().lower()
        if name.endswith("_archived") and (value is True or str(value).strip().lower() == "true"):
            found.append("archived")
        elif name.endswith("_state"):
            tag = _OPENAEV_LIFECYCLE_STATES.get(str(value or "").strip().lower())
            if tag:
                found.append(tag)
        elif name.endswith("_end_date") and value not in (None, ""):
            ended = openaev_last_seen(value)
            if ended and datetime.fromisoformat(ended.replace("Z", "+00:00")) <= now:
                found.append("retired")
    for tag in asset.get("asset_tags") or []:
        label = str(tag.get("tag_name") if isinstance(tag, dict) else tag or "").strip().lower()
        prefix, sep, value = label.partition(":")
        if sep and prefix.endswith("-state"):
            mapped = _OPENAEV_LIFECYCLE_STATES.get(value.strip())
            if mapped:
                found.append(mapped)
    return list(dict.fromkeys(found))


#: OpenAEV ``ai_target_modality`` values an asset keeps, lower-cased.
_AI_MODALITIES: frozenset[str] = frozenset({"text", "vision", "audio", "multimodal"})


def openaev_ai_target_fields(asset: dict[str, Any]) -> dict[str, Any]:
    """The ``ai_target_*`` fields of an OpenAEV AI target an asset row keeps (#1501).

    Provider, endpoint, model and modality; the token, the configuration and the system
    prompt are never read (they may carry a credential).
    """
    from app.services.organization.profile import AI_TARGET_PROVIDERS

    provider = lower_text(asset.get("ai_target_provider"))
    modality = lower_text(asset.get("ai_target_modality"))
    return {
        "ai_target_provider": provider if provider in AI_TARGET_PROVIDERS else "",
        "ai_target_endpoint": str(asset.get("ai_target_endpoint") or "").strip()[:500],
        "ai_target_model": str(asset.get("ai_target_model") or "").strip()[:200],
        "ai_target_modality": modality if modality in _AI_MODALITIES else "",
    }


#: OpenAEV ``endpoint_platform`` values that name no operating system.
_OPENAEV_NO_PLATFORM: frozenset[str] = frozenset({"", "unknown", "generic", "internal"})


def openaev_os_family(platform: Any) -> str:
    """OpenAEV's ``endpoint_platform`` as an OS family, the names the Intune and Defender sources use."""
    text = str(platform or "").strip()
    return "" if text.lower() in _OPENAEV_NO_PLATFORM else os_family(text)


def _openaev_list(value: Any) -> list[str]:
    """A list field of an OpenAEV endpoint (``asset_ips``, ``asset_mac_addresses``), non-empty values, ten at most."""
    values = value if isinstance(value, list) else [value] if value else []
    return [text for text in dict.fromkeys(str(v).strip()[:64] for v in values if v is not None) if text][:10]


#: OpenAEV ``asset_status`` values (lower-cased) an asset row keeps (#1134 S4, CTEM-27).
OPENAEV_ASSET_STATUSES: frozenset[str] = frozenset({"active", "inactive", "agentless", "stale"})


def openaev_last_seen(value: Any) -> str:
    """OpenAEV's ``asset_last_seen`` (an ISO instant or epoch seconds) as ISO 8601 UTC, "" when unreadable."""
    if value is None or value == "":
        return ""
    try:
        if isinstance(value, (int, float)):
            seen = datetime.fromtimestamp(float(value), tz=UTC)
        else:
            seen = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            seen = seen.replace(tzinfo=UTC) if seen.tzinfo is None else seen.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        return ""
    return seen.isoformat(timespec="seconds").replace("+00:00", "Z")


def openaev_asset_group(group: dict[str, Any]) -> AssetGroupEntry | None:
    """An OpenAEV asset group as an ``asset_groups`` entry."""
    name = str(group.get("asset_group_name") or "").strip()
    group_id = str(group.get("asset_group_id") or "").strip()
    if not name or not group_id:
        return None
    description = str(group.get("asset_group_description") or "").strip()
    return AssetGroupEntry(
        name=name[:200], description=description[:1000], source="openaev", external_id=group_id[:200]
    )


def openaev_ai_target(asset: dict[str, Any]) -> AssetEntry | None:
    """An OpenAEV AI target as an asset of category ``ai_target``, every field kept (#1501; no forced kind)."""
    if not lower_text(asset.get("asset_category")):
        asset = {**asset, "asset_category": "ai_target"}
    row = openaev_asset(asset)
    if row is None or row.category != "ai_target":
        return None
    return row


def openaev_filter_group(filters: dict[str, Any], *, asset_ids: list[str] | None = None) -> dict[str, Any] | None:
    """The OpenAEV ``filterGroup`` of an asset import: every filter given, ANDed."""
    parts: list[dict[str, Any]] = []
    if asset_ids is not None:
        parts.append({"key": "asset_id", "mode": "or", "operator": "eq", "values": asset_ids})
    for key, field_name, operator in (
        ("tags", "asset_tags", "contains"),
        ("category", "asset_category", "eq"),
        ("subcategory", "asset_subcategory", "eq"),
        ("criticality", "asset_criticality", "eq"),
        ("platform", "endpoint_platform", "eq"),
        ("type", "security_platform_type", "eq"),
    ):
        values = chosen(filters, key)
        if values:
            parts.append({"key": field_name, "mode": "or", "operator": operator, "values": values})
    return {"mode": "and", "filters": parts} if parts else None


async def _openaev_search(
    base_url: str, headers: dict[str, Any], path: str, filter_group: dict[str, Any] | None, text: str = ""
) -> ReadResult:
    from app.integrations.providers.openaev._common import _api, _search_body

    result = ReadResult()
    page = 0
    items: list[dict[str, Any]] = []
    while len(items) < READ_ALL:
        resp, err = await _api(
            base_url,
            headers,
            "post",
            path,
            "organization import",
            json=_search_body(page=page, size=200, filter_group=filter_group, text_search=text),
            retry_transient=True,
        )
        if err or resp is None:
            result.error = failure(f"OpenAEV: {err or 'no answer'}", err)
            return result
        data = resp.json()
        content = (data.get("content") if isinstance(data, dict) else data) or []
        if result.total is None and isinstance(data, dict) and data.get("totalElements") is not None:
            result.total = int(data["totalElements"])
        items.extend(i for i in content if isinstance(i, dict))
        if len(content) < 200 or (result.total is not None and len(items) >= result.total):
            break
        page += 1
    result.truncated = result.total is not None and result.total > READ_ALL
    result.rows = items[:READ_ALL]
    return result


def _reads_ai_targets(filters: dict[str, Any], batch_type: str) -> bool:
    """Whether an OpenAEV assets read includes the AI targets: no endpoint-only filter, no other batch type."""
    picked = batch_taxonomy(batch_type) if batch_type else None
    if picked and picked[0] != "ai_target":
        return False
    if chosen(filters, "platform"):
        return False
    categories = [c.lower() for c in chosen(filters, "category")]
    return not categories or "ai_target" in categories


#: OpenAEV ``asset_type`` values another read already serves whole: the endpoints (``/api/endpoints/search``,
#: hostname, IPs and MACs included) and the AI targets (their own section).
_OPENAEV_TYPES_READ_ELSEWHERE: frozenset[str] = frozenset({"endpoint", "ai_target"})


async def _openaev_inventory(
    base_url: str, headers: dict[str, Any], filter_group: dict[str, Any] | None, *, endpoints_only: bool = False
) -> ReadResult:
    """Every OpenAEV asset of an assets import: the endpoints whole, then the rest of the inventory.

    ``/api/endpoints/search`` answers the endpoints only; a web application, a cloud resource, a SaaS
    application or a network device created as a generic asset lives in the unified inventory
    (``/api/assets/search``), thin (no hostname) but named and categorised. Without this second read
    those assets never reached the XTM One inventory, so no other product could find them there.
    A platform filter names endpoints alone: the second read is skipped.
    """
    read = await _openaev_search(base_url, headers, "/api/endpoints/search", filter_group)
    if read.error or endpoints_only:
        return read
    rest = await _openaev_search(base_url, headers, "/api/assets/search", filter_group)
    if rest.error:
        return ReadResult(error=rest.error)
    seen = {str(r.get("asset_id") or "") for r in read.rows}
    others = [
        r
        for r in rest.rows
        if str(r.get("asset_type") or "").strip().lower() not in _OPENAEV_TYPES_READ_ELSEWHERE
        and str(r.get("asset_id") or "") not in seen
    ]
    read.rows = (read.rows + others)[:READ_ALL]
    read.truncated = read.truncated or rest.truncated or (bool(others) and len(read.rows) >= READ_ALL)
    if read.total is not None:
        read.total += len(others)
    return read


async def _openaev_members_by_group(
    base_url: str, headers: dict[str, Any], group_ids: list[str]
) -> tuple[dict[str, list[str]], str | None]:
    """The asset ids of each group, static members and dynamic matches alike (a dynamic group resolved)."""
    from app.integrations.providers.openaev._common import _api

    out: dict[str, list[str]] = {}
    for group_id in group_ids:
        resp, err = await _api(
            base_url, headers, "get", f"/api/asset_groups/{group_id}", "read asset group", retry_transient=True
        )
        if err or resp is None:
            return {}, failure(f"OpenAEV asset group {group_id}: {err or 'no answer'}", err)
        data = resp.json() if resp is not None else {}
        ids = [
            str(a) for key in ("asset_group_assets", "asset_group_dynamic_assets") for a in (data.get(key) or []) if a
        ]
        out[group_id] = list(dict.fromkeys(ids))
    return out, None


async def _openaev_group_members(
    base_url: str, headers: dict[str, Any], group_ids: list[str]
) -> tuple[list[str], str | None]:
    """Every asset id of the given groups, static members and dynamic matches alike."""
    by_group, err = await _openaev_members_by_group(base_url, headers, group_ids)
    if err:
        return [], err
    return list(dict.fromkeys(m for ids in by_group.values() for m in ids)), None


async def _openaev_group_memberships(base_url: str, headers: dict[str, Any], read: ReadResult) -> None:
    """Carry every OpenAEV group's members on an assets read, so the records it creates join their groups (#4028).

    The ``asset_groups`` sync binds a member to the OpenAEV record holding its id; a record the
    ``assets`` sync creates after it (a later run, a host OpenAEV re-created) stayed out of its
    groups until the next groups run. The assets read answers the members too, and
    :func:`apply_record_import` writes them once its records exist, whatever the order of the two
    syncs. Only the groups already in the inventory are touched (:func:`sync_group_members` keys on
    them). A failed member read keeps the stored memberships and never fails the assets sync.
    """
    groups = await _openaev_search(base_url, headers, "/api/asset_groups/search", None)
    ids = [str(g.get("asset_group_id") or "") for g in groups.rows if isinstance(g, dict)]
    ids = [i for i in ids if i]
    if groups.error or groups.truncated or not ids:
        if groups.error:
            logger.warning("OpenAEV assets import: group memberships not read: %s", groups.error)
        return
    members, err = await _openaev_members_by_group(base_url, headers, ids)
    if err:
        logger.warning("OpenAEV assets import: group memberships not read: %s", err)
        return
    read.members, read.members_source = members, "openaev"


async def _read_openaev(
    db: AsyncSession, user_id: str, section: str, filters: dict[str, Any], batch_type: str
) -> ReadResult:
    from app.services.ctem_metrics_collector import _user_creds

    creds = await _user_creds(db, user_id, "openaev")
    if creds is None:
        return ReadResult(
            error=failure("OpenAEV: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL)
        )
    base_url, headers = creds
    text = str(filters.get("search") or "").strip()
    if section == "assets":
        asset_ids = None
        groups = chosen(filters, "asset_groups")
        if groups:
            asset_ids, err = await _openaev_group_members(base_url, headers, groups)
            if err:
                return ReadResult(error=err)
            if not asset_ids:
                return ReadResult(total=0)
        read = await _openaev_inventory(
            base_url,
            headers,
            openaev_filter_group(filters, asset_ids=asset_ids),
            endpoints_only=bool(chosen(filters, "platform")),
        )
        read.rows = [r for r in (openaev_asset(a, batch_type) for a in read.rows) if r]
        if read.error:
            return read
        await _openaev_group_memberships(base_url, headers, read)
        if not _reads_ai_targets(filters, batch_type):
            return read
        # #1501: OpenAEV's AI targets are assets too; an assets sync keeps them (and never drops them as gone).
        targets = await _openaev_search(
            base_url, headers, "/api/ai_targets/search", openaev_filter_group(filters, asset_ids=asset_ids)
        )
        if targets.error:
            return ReadResult(error=targets.error)
        read.rows += [r for r in (openaev_ai_target(a) for a in targets.rows) if r]
        read.truncated = read.truncated or targets.truncated
        if read.total is not None and targets.total is not None:
            read.total += targets.total
        return read
    if section == "asset_groups":
        tags = chosen(filters, "tags")
        group = (
            {
                "mode": "and",
                "filters": [{"key": "asset_group_tags", "mode": "or", "operator": "contains", "values": tags}],
            }
            if tags
            else None
        )
        read = await _openaev_search(base_url, headers, "/api/asset_groups/search", group, text)
        read.rows = [r for r in (openaev_asset_group(g) for g in read.rows) if r]
        if read.error or not read.rows:
            return read
        # #1556: each group's members, kept in sync as memberships of the OpenAEV asset records.
        members, err = await _openaev_members_by_group(base_url, headers, [r.external_id for r in read.rows])
        if err:
            read.error = err
            return read
        read.members, read.members_source = members, "openaev"
        return read
    if section == "software":
        read = await _openaev_search(base_url, headers, "/api/security_platforms/search", openaev_filter_group(filters))
        seen: set[str] = set()
        rows: list[SoftwareEntry] = []
        for item in read.rows:
            product = str(item.get("asset_name") or item.get("security_platform_name") or "").strip()
            if product and product.casefold() not in seen:
                seen.add(product.casefold())
                # A product is keyed on its name: several security platforms may run one product.
                rows.append(
                    SoftwareEntry(product=product[:200], source="openaev", external_id=product.casefold()[:200])
                )
        read.rows = rows
        return read
    return ReadResult(error=f"OpenAEV cannot feed {section}")


async def _openaev_options(db: AsyncSession, user_id: str, section: str) -> FilterOptions:
    from app.integrations.providers.openaev._common import _api
    from app.services.ctem_metrics_collector import _user_creds

    result = FilterOptions()
    if section == "assets":
        result.options.update(taxonomy_options(upper=True))
        result.options["platform"] = [option(p) for p in OPENAEV_PLATFORMS]
    if section == "software":
        # OpenAEV's security platform types are the subcategories of its security_platform category.
        result.options["type"] = [option(s.upper()) for s in ASSET_TAXONOMY["security_platform"]]
    wanted = set(source_filters(section, "openaev")) & {"tags", "asset_groups"}
    if not wanted:
        return result
    creds = await _user_creds(db, user_id, "openaev")
    if creds is None:
        result.unavailable = {k: "not_connected" for k in wanted}
        return result
    base_url, headers = creds
    for key, path, id_key, name_key in (
        ("tags", "/api/tags", "tag_id", "tag_name"),
        ("asset_groups", "/api/asset_groups", "asset_group_id", "asset_group_name"),
    ):
        if key not in wanted:
            continue
        resp, err = await _api(base_url, headers, "get", path, f"list {key}", retry_transient=True)
        if err or resp is None:
            logger.warning("Organization import: OpenAEV %s unreadable: %s", key, err or "no answer")
            result.unavailable[key] = "unreadable"
            continue
        items = resp.json()
        items = items.get("content") if isinstance(items, dict) else items
        result.options[key] = [
            option(i[id_key], i.get(name_key)) for i in (items or []) if isinstance(i, dict) and i.get(id_key)
        ][:1000]
    return result


class _OpenAEVReader(SourceReader):
    async def status(self, db: AsyncSession, user_id: str, source: str) -> SourceStatus:
        return await token_status(db, user_id, source)

    async def read(
        self, db: AsyncSession, user_id: str, source: str, section: str, filters: dict[str, Any], batch_type: str
    ) -> ReadResult:
        return await _read_openaev(db, user_id, section, filters, batch_type)

    async def options(self, db: AsyncSession, user_id: str, source: str, section: str) -> FilterOptions:
        return await _openaev_options(db, user_id, section)


READER = _OpenAEVReader()
