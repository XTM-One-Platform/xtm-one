# SPDX-License-Identifier: Apache-2.0

"""Tenable Vulnerability Management as an inventory source (#3928, slice 2a).

Reads the asset export (``POST /assets/export``, then its status and chunks; read-only, the same export
the vulnerability sync of #3927 uses): each asset a row (:mod:`scanner_rows`) with the BIOS serial when
Tenable reports it, its installed software (CPE strings) as software with versions, its tags
(``category:value``) as asset groups.

The mapping is pure and tested on recorded export chunks.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.failures import failure
from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (
    EndpointRead,
    _hostname_and_fqdn,
    _seen,
    _text,
    os_family,
    taxonomy,
)
from app.services.inventory.connectors.reading import GroupRead, SourceAccess
from app.services.inventory.connectors.scanner_rows import (
    COVERAGE_FILTER_VALUES,
    TagGroups,
    as_list,
    coverage_tags,
    last_seen_days,
    mac_strings,
    strings,
    tag_groups_read,
    wanted_coverage,
)
from app.services.inventory.systems import without_publisher

logger = logging.getLogger(__name__)

TENABLE = "tenable"
LABEL = "Tenable"
ACCESS = SourceAccess(
    TENABLE, LABEL, scope="API keys of a user with the Can View permission on the assets (Basic role or higher)"
)
credential = ACCESS.credential
connection_status = ACCESS.connection_status

FILTER_VALUES: dict[str, tuple[str, ...]] = {**COVERAGE_FILTER_VALUES, "skip_software": ("true",)}

#: Assets per export chunk, polls of the export status and the pause between them.
CHUNK_SIZE = 1000
EXPORT_POLLS = 60
EXPORT_POLL_SECONDS = 5.0
#: Chunks read at most: past it the export is cut and the read answers an error.
MAX_CHUNKS = 200
#: Installed software entries kept per asset at most.
MAX_SOFTWARE_PER_ASSET = 2000

Sleep = Callable[[float], Awaitable[Any]]

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def coverage(asset: Mapping[str, Any]) -> str:
    """How Tenable sees an asset: ``agent``, ``authenticated`` (a credentialed scan) or ``unauthenticated``."""
    if asset.get("has_agent") or asset.get("agent_uuid"):
        return "agent"
    if asset.get("last_authenticated_scan_date"):
        return "authenticated"
    return "unauthenticated"


def cloud_resource_id(asset: Mapping[str, Any]) -> str:
    """The cloud resource id the AWS and Azure sources key the same machine on, when Tenable reports one."""
    instance = _text(asset.get("aws_ec2_instance_id"), 40)
    region = _text(asset.get("aws_region"), 40)
    owner = _text(asset.get("aws_owner_id"), 20)
    if instance and region and owner:
        return f"arn:aws:ec2:{region}:{owner}:instance/{instance}"
    return _text(asset.get("azure_resource_id"), 300)


def tag_groups(asset: Mapping[str, Any]) -> TagGroups:
    """The Tenable tags of an asset as (uuid or ``category:value``, ``category: value``) pairs."""
    out: TagGroups = []
    for tag in as_list(asset.get("tags")):
        if not isinstance(tag, Mapping):
            continue
        key, value = _text(tag.get("key"), 100), _text(tag.get("value"), 100)
        if not key or not value:
            continue
        out.append((_text(tag.get("uuid"), 64) or f"{key}:{value}", f"{key}: {value}"))
    return out


def asset_row(asset: Mapping[str, Any]) -> dict[str, Any]:
    """A Tenable asset as an asset row (source ``tenable``, its asset UUID as external id); ``{}`` without an id."""
    asset_id = _text(asset.get("id"), 64)
    if not asset_id:
        return {}
    fqdns = strings(asset.get("fqdns"))
    hostnames = strings(asset.get("hostnames")) + strings(asset.get("netbios_names"))
    ips = (strings(asset.get("ipv4s"), 64) + strings(asset.get("ipv6s"), 64))[:10]
    os_name = next(iter(strings(asset.get("operating_systems"), 120)), "")
    # Tenable names the vendor first ("Microsoft Windows Server 2022"); the endpoint taxonomy reads the product.
    product = without_publisher(os_name)
    category, subcategory = taxonomy(product)
    system_types = [s.lower() for s in strings(asset.get("system_types"), 60)]
    if category == "generic_asset" and any(t in {"router", "switch", "firewall"} for t in system_types):
        category, subcategory = "network_device", next(t for t in system_types if t in {"router", "switch", "firewall"})
    hostname, fqdn = _hostname_and_fqdn(fqdns[0] if fqdns else (hostnames[0] if hostnames else ""))
    if not hostname and hostnames:
        hostname = hostnames[0][:255]
    return {
        "name": (fqdn or hostname or (ips[0] if ips else "") or asset_id)[:200],
        "category": category,
        "subcategory": subcategory,
        "tags": coverage_tags(TENABLE, coverage(asset), tag_groups(asset)),
        "source": TENABLE,
        "external_id": asset_id,
        "serial": _text(asset.get("serial_number") or asset.get("bios_uuid")),
        "hostname": hostname,
        "fqdn": fqdn,
        "mac": mac_strings(asset.get("mac_addresses")),
        "ip": ips,
        "os_family": os_family(product),
        "os_version": os_name[:80],
        "cloud_resource_id": cloud_resource_id(asset),
        "last_seen": _seen(asset.get("last_seen")),
    }


def software_of(cpe: str) -> dict[str, str] | None:
    """One installed software CPE (2.2 ``cpe:/a:v:p:ver`` or 2.3 ``cpe:2.3:a:v:p:ver``) as a software entry."""
    text = _text(cpe, 400)
    if text.startswith("cpe:2.3:"):
        parts = text[8:].split(":")
    elif text.startswith("cpe:/"):
        parts = text[5:].split(":")
    else:
        return None
    if len(parts) < 3 or parts[0] not in {"a", "o"} or not parts[2]:
        return None

    def clean(value: str) -> str:
        return value.replace("\\", "").replace("_", " ").strip() if value not in {"*", "-"} else ""

    version = clean(parts[3]) if len(parts) > 3 else ""
    return {"vendor": clean(parts[1])[:200], "product": clean(parts[2])[:300], "version": version[:100] or "unknown"}


def asset_software(asset: Mapping[str, Any]) -> list[dict[str, str]]:
    """The installed software Tenable reports on an asset, deduplicated (``version`` ``unknown`` when none)."""
    out: dict[tuple[str, str, str], dict[str, str]] = {}
    for cpe in as_list(asset.get("installed_software"))[:MAX_SOFTWARE_PER_ASSET]:
        entry = software_of(str(cpe or ""))
        if entry and entry["product"]:
            out.setdefault((entry["vendor"].lower(), entry["product"].lower(), entry["version"].lower()), entry)
    return list(out.values())


def coverage_matches(asset: Mapping[str, Any], filters: Mapping[str, Any]) -> bool:
    wanted = wanted_coverage(filters)
    return not wanted or coverage(asset) in wanted


def export_body(filters: Mapping[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """The asset export request: every asset, or only those seen in the last ``last_seen_days`` days."""
    body: dict[str, Any] = {"chunk_size": CHUNK_SIZE}
    days = last_seen_days(filters)
    if days:
        since = (now or datetime.now(UTC)) - timedelta(days=days)
        body["filters"] = {"last_assessed": int(since.timestamp())}
    return body


# ── Reading (I/O) ─────────────────────────────────────────────────────


async def export_assets(
    token: str, filters: Mapping[str, Any], *, client: Any = None, sleep: Sleep = asyncio.sleep
) -> tuple[list[Mapping[str, Any]], str]:
    """Every asset of a Tenable asset export (``base_url||access_key||secret_key``), or the error; never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.tenable import build_tenable_headers, tenable_api_base

    base_url, access_key, secret_key = (p.strip() for p in parse_compound_token(token, 3, greedy_last=True))
    if not access_key or not secret_key:
        return [], ACCESS.no_token()
    api = tenable_api_base(base_url)
    headers = build_tenable_headers(access_key, secret_key)

    async def call(http: Any, method: str, path: str, **kwargs: Any) -> tuple[Any, str]:
        resp, err = await safe_request(
            http,
            method,
            f"{api}{path}",
            LABEL,
            "read the asset inventory",
            headers=headers,
            expected_statuses={401, 403},
            **kwargs,
        )
        if resp is not None and resp.status_code in (401, 403):
            return None, ACCESS.refused(resp.status_code)
        if err or resp is None:
            return None, err or "Tenable: no answer"
        return resp.json(), ""

    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        started, err = await call(http, "post", "/assets/export", json=export_body(filters))
        if err:
            return [], err
        export_uuid = _text((started or {}).get("export_uuid"), 64)
        if not export_uuid:
            return [], "Tenable: the asset export answered no id"
        status: dict[str, Any] = {}
        for _ in range(EXPORT_POLLS):
            status, err = await call(http, "get", f"/assets/export/{export_uuid}/status")
            if err:
                return [], err
            status = status or {}
            if str(status.get("status") or "").upper() in {"FINISHED", "ERROR", "CANCELLED"}:
                break
            await sleep(EXPORT_POLL_SECONDS)
        if str(status.get("status") or "").upper() != "FINISHED":
            return [], f"Tenable: asset export {str(status.get('status') or 'not finished').lower()}"
        # A FINISHED export can still carry failed or cancelled chunks: its asset list is then
        # partial, and a partial read must never retire the assets it misses (#3998 review).
        lost = len(status.get("chunks_failed") or []) + len(status.get("chunks_cancelled") or [])
        if lost:
            return [], f"Tenable: asset export incomplete ({lost} chunk(s) failed or cancelled)"
        chunks = list(status.get("chunks_available") or [])
        if len(chunks) > MAX_CHUNKS:
            return [], f"Tenable: asset export cut at {MAX_CHUNKS} chunks"
        assets: list[Mapping[str, Any]] = []
        for chunk in chunks:
            body, err = await call(http, "get", f"/assets/export/{export_uuid}/chunks/{chunk}")
            if err:
                return [], err
            assets.extend(a for a in (body if isinstance(body, list) else []) if isinstance(a, Mapping))
        return assets, ""
    except Exception as exc:  # reported, never guessed
        logger.warning("Tenable asset export failed: %s", format_exception_message(exc))
        return [], failure(f"{TENABLE}: {type(exc).__name__}", exc)
    finally:
        if own:
            await http.__aexit__(None, None, None)


async def read_assets(
    token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None, sleep: Sleep = asyncio.sleep
) -> EndpointRead:
    """The assets with their installed software, ``limit`` rows at most."""
    result = EndpointRead()
    assets, err = await export_assets(token, filters, client=client, sleep=sleep)
    if err:
        result.error = err
        return result
    software = not bool(filters.get("skip_software"))
    kept = [a for a in assets if coverage_matches(a, filters)]
    result.total = len(kept)
    result.truncated = len(kept) > limit
    for asset in kept[:limit]:
        row = asset_row(asset)
        if not row:
            continue
        result.rows.append(row)
        if software:
            entries = asset_software(asset)
            if entries:
                result.software[row["external_id"]] = entries
                result.software_rows += len(entries)
    return result


async def read_groups(
    token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None, sleep: Sleep = asyncio.sleep
) -> GroupRead:
    """The tags as asset groups, each holding the assets it tags."""
    assets, err = await export_assets(token, {}, client=client, sleep=sleep)
    tagged = [(_text(a.get("id"), 64), tag_groups(a)) for a in assets]
    return tag_groups_read(TENABLE, LABEL, tagged, err, filters, limit=limit)
