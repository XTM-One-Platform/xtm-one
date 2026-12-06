# SPDX-License-Identifier: Apache-2.0

"""Vulnerability scanners as inventory sources (#3928, slice 2a): Tenable Vulnerability Management first.

The assets a scanner sees are the ones nobody else may list: a host found on a network
scan, a server no endpoint agent was ever installed on. Source ``tenable`` reads the
asset export of Tenable Vulnerability Management (``POST /assets/export``, then its
status and chunks; read-only, the same export the vulnerability sync of #3927 uses):

- each asset becomes a row with the identity keys of ``organization_asset_identity``
  (hostname, FQDN, IP and MAC addresses, the BIOS serial when Tenable reports it) and,
  when Tenable saw it in a cloud, the cloud resource id the AWS and Azure sources write
  (an EC2 instance ARN, an Azure resource id), so one host seen by Tenable, Defender,
  CrowdStrike, AWS or Wiz merges into one asset;
- how Tenable sees it is a tag: ``tenable:agent`` when a Nessus agent reports it,
  ``tenable:authenticated`` when a credentialed scan assessed it, else
  ``tenable:unauthenticated`` (network discovery only); ``scanner:no_agent`` marks an
  asset Tenable reaches with no agent of its own, the starting point of the unmanaged
  asset review (which other endpoint source manages it is the asset store's merge);
- its installed software (CPE strings) becomes software with versions;
- its tags (``category:value``) are the asset groups (section ``asset_groups``).

The mapping is pure and tested on recorded export chunks. An export that failed, timed
out or was cut answers an error, so a sync retires nothing on a partial read.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.core.utils import format_exception_message
from app.services.organization_context_microsoft import (
    REASON_NO_TOKEN,
    REASON_NOT_CONNECTED,
    EndpointRead,
    _hostname_and_fqdn,
    _seen,
    _text,
    has_credential,
    os_family,
    taxonomy,
)

if TYPE_CHECKING:
    from app.services.organization_context_groups import GroupRead

logger = logging.getLogger(__name__)

TENABLE = "tenable"
SOURCES: tuple[str, ...] = (TENABLE,)
LABELS: dict[str, str] = {TENABLE: "Tenable"}
#: The permission each source needs, named in the error when the API refuses.
REQUIRED_SCOPES: dict[str, str] = {
    TENABLE: "API keys of a user with the Can View permission on the assets (Basic role or higher)",
}
#: The filters of section ``assets``, in the order the Sources panel shows them.
FILTERS: dict[str, tuple[str, ...]] = {TENABLE: ("scan_coverage", "last_seen_days", "skip_software")}
#: The filters of section ``asset_groups``.
GROUP_FILTERS: tuple[str, ...] = ("search",)
#: The fixed values of those filters.
FILTER_VALUES: dict[str, dict[str, tuple[str, ...]]] = {
    TENABLE: {
        "scan_coverage": ("agent", "authenticated", "unauthenticated"),
        "last_seen_days": ("7", "30", "90"),
        "skip_software": ("true",),
    }
}

#: Assets per export chunk, polls of the export status and the pause between them.
CHUNK_SIZE = 1000
EXPORT_POLLS = 60
EXPORT_POLL_SECONDS = 5.0
#: Chunks read at most: past it the export is cut and the read answers an error.
MAX_CHUNKS = 200
#: Installed software entries kept per asset at most.
MAX_SOFTWARE_PER_ASSET = 2000
#: Members kept per tag group at most.
MAX_MEMBERS_PER_GROUP = 5000

Sleep = Callable[[float], Awaitable[Any]]

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else ([] if value in (None, "") else [value])


def _strings(value: Any, limit: int = 255) -> list[str]:
    return list(dict.fromkeys(_text(v, limit) for v in _list(value) if _text(v, limit)))


def _macs(value: Any) -> list[str]:
    out: list[str] = []
    for item in _strings(value, 64):
        text = item.replace("-", ":").lower()
        if len(text) == 12 and ":" not in text:
            text = ":".join(text[i : i + 2] for i in range(0, 12, 2))
        out.append(text)
    return list(dict.fromkeys(out))[:10]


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


def tag_groups(asset: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The Tenable tags of an asset as (uuid or ``category:value``, ``category: value``) pairs."""
    out: list[tuple[str, str]] = []
    for tag in _list(asset.get("tags")):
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
    fqdns = _strings(asset.get("fqdns"))
    hostnames = _strings(asset.get("hostnames")) + _strings(asset.get("netbios_names"))
    ips = (_strings(asset.get("ipv4s"), 64) + _strings(asset.get("ipv6s"), 64))[:10]
    os_name = next(iter(_strings(asset.get("operating_systems"), 120)), "")
    # Tenable names the vendor first ("Microsoft Windows Server 2022"); the endpoint taxonomy reads the product.
    product = os_name[10:] if os_name.lower().startswith("microsoft ") else os_name
    category, subcategory = taxonomy(product)
    system_types = [s.lower() for s in _strings(asset.get("system_types"), 60)]
    if category == "generic_asset" and any(t in {"router", "switch", "firewall"} for t in system_types):
        category, subcategory = "network_device", next(t for t in system_types if t in {"router", "switch", "firewall"})
    hostname, fqdn = _hostname_and_fqdn(fqdns[0] if fqdns else (hostnames[0] if hostnames else ""))
    if not hostname and hostnames:
        hostname = hostnames[0][:255]
    seen_by = coverage(asset)
    tags = [f"tenable:{seen_by}"]
    if seen_by != "agent":
        tags.append("scanner:no_agent")
    tags.extend(f"tag:{name}"[:60] for _gid, name in tag_groups(asset))
    return {
        "name": (fqdn or hostname or (ips[0] if ips else "") or asset_id)[:200],
        "category": category,
        "subcategory": subcategory,
        "tags": list(dict.fromkeys(tags))[:50],
        "source": TENABLE,
        "external_id": asset_id,
        "serial": _text(asset.get("serial_number") or asset.get("bios_uuid")),
        "hostname": hostname,
        "fqdn": fqdn,
        "mac": _macs(asset.get("mac_addresses")),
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
    for cpe in _list(asset.get("installed_software"))[:MAX_SOFTWARE_PER_ASSET]:
        entry = software_of(str(cpe or ""))
        if entry and entry["product"]:
            out.setdefault((entry["vendor"].lower(), entry["product"].lower(), entry["version"].lower()), entry)
    return list(out.values())


def coverage_matches(asset: Mapping[str, Any], filters: Mapping[str, Any]) -> bool:
    wanted = {str(v).strip().lower() for v in _list(filters.get("scan_coverage")) if str(v).strip()}
    return not wanted or coverage(asset) in wanted


def export_body(filters: Mapping[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """The asset export request: every asset, or only those seen in the last ``last_seen_days`` days."""
    body: dict[str, Any] = {"chunk_size": CHUNK_SIZE}
    try:
        days = int(filters.get("last_seen_days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days > 0:
        since = (now or datetime.now(UTC)) - timedelta(days=days)
        body["filters"] = {"last_assessed": int(since.timestamp())}
    return body


def missing_scope_message(source: str, status: int) -> str:
    return (
        f"{LABELS[source]} refused the read (HTTP {status}): the connected integration needs "
        f"{REQUIRED_SCOPES[source]}, then run the source again"
    )


def not_connected_message(source: str) -> str:
    return f"no {LABELS[source]} integration is connected"


def no_token_message(source: str) -> str:
    return f"no credential for the {LABELS[source]} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str, source: str) -> tuple[str | None, str]:
    """The compound token of *source*'s integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it
    from app.services.organization_context_microsoft import _integration

    integ = await _integration(db, user_id, source)
    if integ is None:
        return None, not_connected_message(source)
    token = await it._get_token(db, str(integ.id), source, user_id=user_id)
    if not token:
        return None, no_token_message(source)
    return token, ""


async def connection_status(db: Any, user_id: str, source: str) -> tuple[bool, str, str]:
    """Whether *source* has an integration this administrator may read with (no API call)."""
    from app.services.organization_context_microsoft import _integration

    integ = await _integration(db, user_id, source)
    if integ is None:
        return False, not_connected_message(source), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(source), REASON_NO_TOKEN
    return True, "", ""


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
        return [], no_token_message(TENABLE)
    api = tenable_api_base(base_url)
    headers = build_tenable_headers(access_key, secret_key)

    async def call(http: Any, method: str, path: str, **kwargs: Any) -> tuple[Any, str]:
        resp, err = await safe_request(
            http,
            method,
            f"{api}{path}",
            "Tenable",
            "read the asset inventory",
            headers=headers,
            expected_statuses={401, 403},
            **kwargs,
        )
        if resp is not None and resp.status_code in (401, 403):
            return None, missing_scope_message(TENABLE, resp.status_code)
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
        return [], f"{TENABLE}: {type(exc).__name__}"
    finally:
        if own:
            await http.__aexit__(None, None, None)


async def read_assets(
    token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None, sleep: Sleep = asyncio.sleep
) -> EndpointRead:
    """Tenable assets and their installed software (``limit`` rows at most)."""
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
    """Tenable tags as asset groups, each holding the Tenable asset ids it tags (#1556 model)."""
    from app.services.organization_context_groups import GroupRead, group_row, matches_search

    result = GroupRead()
    wanted = dict(filters)
    assets, err = await export_assets(token, {}, client=client, sleep=sleep)
    if err:
        result.error = err
        return result
    names: dict[str, str] = {}
    members: dict[str, list[str]] = {}
    for asset in assets:
        asset_id = _text(asset.get("id"), 64)
        for gid, name in tag_groups(asset):
            if not matches_search(name, wanted):
                continue
            names.setdefault(gid, name)
            group = members.setdefault(gid, [])
            if asset_id and len(group) < MAX_MEMBERS_PER_GROUP:
                group.append(asset_id)
    ordered = sorted(names, key=lambda g: names[g].casefold())
    result.total = len(ordered)
    result.truncated = len(ordered) > limit
    for gid in ordered[:limit]:
        row = group_row(TENABLE, f"tenable:tag:{gid}", f"Tenable tag {names[gid]}", "", ["tenable:tag"])
        result.rows.append(row)
        result.members[row["external_id"]] = list(dict.fromkeys(members.get(gid, [])))
    return result
