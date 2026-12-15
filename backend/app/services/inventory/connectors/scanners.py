# SPDX-License-Identifier: Apache-2.0

"""Vulnerability scanners as inventory sources (#3928, slice 2): Tenable, Qualys VMDR and Rapid7 InsightVM.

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

Sources ``qualys`` (slice 2b) and ``rapid7`` (slice 2b) read the asset list of the scanner the
same way, read-only and without its vulnerabilities: the Qualys host list
(``GET /api/2.0/fo/asset/host/`` with ``details=All`` and ``show_tags=1``, every page by the
``id_min`` of its truncation warning, parsed with defusedxml) and the InsightVM cloud assets
(``POST /vm/v4/integration/assets``, every cursor page). The same coverage tags are written
(``qualys:agent`` / ``rapid7:authenticated`` ..., and ``scanner:no_agent``), the scanner's tags
become asset groups, and neither list carries installed software, so neither offers it.

The mapping is pure and tested on recorded export chunks and pages. An export or a page that
failed, timed out or was cut answers an error, so a sync retires nothing on a partial read.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead,
                                                         _hostname_and_fqdn,
                                                         _seen, _text,
                                                         has_credential,
                                                         os_family, taxonomy)

if TYPE_CHECKING:
    from app.services.inventory.connectors.groups import GroupRead

logger = logging.getLogger(__name__)

TENABLE = "tenable"
QUALYS = "qualys"
RAPID7 = "rapid7"
SOURCES: tuple[str, ...] = (TENABLE, QUALYS, RAPID7)
LABELS: dict[str, str] = {TENABLE: "Tenable", QUALYS: "Qualys", RAPID7: "Rapid7 InsightVM"}
#: The permission each source needs, named in the error when the API refuses.
REQUIRED_SCOPES: dict[str, str] = {
    TENABLE: "API keys of a user with the Can View permission on the assets (Basic role or higher)",
    QUALYS: "a user with API access and the hosts in its scope (Reader role or higher)",
    RAPID7: "an Insight platform API key with read access to InsightVM",
}
#: The filters of section ``assets``, in the order the Sources panel shows them; Qualys and Rapid7
#: list no installed software, so they offer no software switch.
FILTERS: dict[str, tuple[str, ...]] = {
    TENABLE: ("scan_coverage", "last_seen_days", "skip_software"),
    QUALYS: ("scan_coverage", "last_seen_days"),
    RAPID7: ("scan_coverage", "last_seen_days"),
}
#: The filters of section ``asset_groups``.
GROUP_FILTERS: tuple[str, ...] = ("search",)
#: The fixed values of those filters.
FILTER_VALUES: dict[str, dict[str, tuple[str, ...]]] = {
    TENABLE: {
        "scan_coverage": ("agent", "authenticated", "unauthenticated"),
        "last_seen_days": ("7", "30", "90"),
        "skip_software": ("true",),
    },
    QUALYS: {"scan_coverage": ("agent", "authenticated", "unauthenticated"), "last_seen_days": ("7", "30", "90")},
    RAPID7: {"scan_coverage": ("agent", "authenticated", "unauthenticated"), "last_seen_days": ("7", "30", "90")},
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
#: Pages of a Qualys host list or an InsightVM asset list read at most: past it the read answers an error.
MAX_PAGES = 200
#: Hosts asked per Qualys page (``truncation_limit``) and assets per InsightVM page.
QUALYS_PAGE = 1000
RAPID7_PAGE = 500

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


def _scanner_row(
    source: str,
    external_id: str,
    *,
    names: list[str],
    ips: list[str],
    macs: list[str],
    os_name: str,
    seen_by: str,
    groups: list[tuple[str, str]],
    cloud_id: str,
    last_seen: str,
) -> dict[str, Any]:
    """The asset row of a Qualys host or an InsightVM asset (the Tenable row's shape and tags)."""
    fqdn_or_host = next((n for n in names if "." in n and not _IPV4.match(n)), "") or next(iter(names), "")
    hostname, fqdn = _hostname_and_fqdn(fqdn_or_host)
    product = os_name[10:] if os_name.lower().startswith("microsoft ") else os_name
    category, subcategory = taxonomy(product)
    tags = [f"{source}:{seen_by}"]
    if seen_by != "agent":
        tags.append("scanner:no_agent")
    tags.extend(f"tag:{name}"[:60] for _gid, name in groups)
    return {
        "name": (fqdn or hostname or (ips[0] if ips else "") or external_id)[:200],
        "category": category,
        "subcategory": subcategory,
        "tags": list(dict.fromkeys(tags))[:50],
        "source": source,
        "external_id": external_id,
        "hostname": hostname,
        "fqdn": fqdn,
        "mac": macs,
        "ip": ips[:10],
        "os_family": os_family(product) if product else "",
        "os_version": os_name[:80],
        "cloud_resource_id": cloud_id,
        "last_seen": last_seen,
    }


_IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def qualys_coverage(host: Mapping[str, Any]) -> str:
    """How Qualys sees a host: its Cloud Agent, a credentialed (authenticated) scan, or a network scan only."""
    if str(host.get("tracking_method") or "").strip().upper() == "AGENT":
        return "agent"
    if host.get("last_vm_auth_scanned_date"):
        return "authenticated"
    return "unauthenticated"


def qualys_row(host: Mapping[str, Any]) -> dict[str, Any]:
    """A Qualys host (one parsed ``HOST`` of the host list) as an asset row; ``{}`` without a host id."""
    host_id = _text(host.get("id"), 64)
    if not host_id:
        return {}
    names = _strings([host.get("fqdn"), host.get("dns"), host.get("netbios")])
    ips = _strings([host.get("ip"), host.get("ipv6")], 64)
    seen = [_seen(host.get(k)) for k in ("last_activity", "last_vuln_scan_datetime", "last_vm_scanned_date")]
    return _scanner_row(
        QUALYS,
        host_id,
        names=names,
        ips=ips,
        macs=[],
        os_name=_text(host.get("os"), 120),
        seen_by=qualys_coverage(host),
        groups=[(gid, name) for gid, name in host.get("tags") or [] if gid and name],
        cloud_id=_text(host.get("cloud_resource_id"), 300),
        last_seen=max((s for s in seen if s), default=""),
    )


def _xml(content: str) -> Any | None:
    import defusedxml.ElementTree as DefusedET  # type: ignore[import-untyped]

    try:
        return DefusedET.fromstring(content)
    except Exception:  # unparseable or refused (entities): no page
        return None


def _xml_text(elem: Any, path: str) -> str:
    child = elem.find(path) if elem is not None else None
    return str(child.text or "").strip() if child is not None else ""


_ID_MIN = re.compile(r"[?&]id_min=(\d+)")
_QUALYS_TAGS = (
    "ID",
    "IP",
    "IPV6",
    "TRACKING_METHOD",
    "DNS",
    "NETBIOS",
    "OS",
    "LAST_ACTIVITY",
    "LAST_VULN_SCAN_DATETIME",
    "LAST_VM_SCANNED_DATE",
    "LAST_VM_AUTH_SCANNED_DATE",
    "CLOUD_RESOURCE_ID",
)


def qualys_page(content: str) -> tuple[list[dict[str, Any]], str, str]:
    """One Qualys host list page (pure): the hosts, the ``id_min`` of the next page (``""`` on the last), an error."""
    root = _xml(content)
    if root is None:
        return [], "", "Qualys: host list page unreadable"
    code = _xml_text(root.find("RESPONSE"), "CODE")
    if code:
        return [], "", f"Qualys: API error {code}"
    hosts: list[dict[str, Any]] = []
    for host in root.findall(".//HOST_LIST/HOST"):
        row: dict[str, Any] = {tag.lower(): _xml_text(host, tag) for tag in _QUALYS_TAGS}
        row["fqdn"] = _xml_text(host, "DNS_DATA/FQDN")
        row["tags"] = [
            (_xml_text(tag, "TAG_ID") or _xml_text(tag, "NAME"), _xml_text(tag, "NAME"))
            for tag in host.findall("TAGS/TAG")
        ]
        hosts.append(row)
    url = _xml_text(root.find(".//WARNING"), "URL")
    match = _ID_MIN.search(url)
    if url and not match:
        return [], "", "Qualys: next host list page unreadable"
    return hosts, match.group(1) if match else "", ""


def rapid7_coverage(asset: Mapping[str, Any]) -> str:
    """How InsightVM sees an asset: its Insight Agent, a scan with working credentials, or a network scan only."""
    if _text(asset.get("agent_id"), 64):
        return "agent"
    for check in _list(asset.get("credential_assessments")):
        if isinstance(check, Mapping) and "SUCCESS" in str(check.get("status") or "").upper():
            return "authenticated"
    return "unauthenticated"


def rapid7_groups(asset: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The InsightVM tags of an asset as (``type:name``, ``name``) pairs."""
    out: list[tuple[str, str]] = []
    for tag in _list(asset.get("tags")):
        if not isinstance(tag, Mapping):
            continue
        name = _text(tag.get("name"), 100)
        if name:
            out.append((f"{_text(tag.get('type'), 40).lower() or 'custom'}:{name}", name))
    return out


def rapid7_row(asset: Mapping[str, Any]) -> dict[str, Any]:
    """An InsightVM asset (``/vm/v4/integration/assets``) as an asset row; ``{}`` without an asset id."""
    asset_id = _text(asset.get("id"), 120)
    if not asset_id:
        return {}
    os_name = _text(asset.get("os_description"), 120) or " ".join(
        p for p in (_text(asset.get("os_name"), 60), _text(asset.get("os_version"), 40)) if p
    )
    seen = [_seen(asset.get(k)) for k in ("last_assessed_for_vulnerabilities", "last_scan_end")]
    return _scanner_row(
        RAPID7,
        asset_id,
        names=_strings(asset.get("host_name")),
        ips=_strings([asset.get("ip"), *_list(asset.get("ipv6"))], 64),
        macs=_macs(asset.get("mac")),
        os_name=os_name,
        seen_by=rapid7_coverage(asset),
        groups=rapid7_groups(asset),
        cloud_id=_text(asset.get("azure_resource_id"), 300),
        last_seen=max((s for s in seen if s), default=""),
    )


def row_matches(row: Mapping[str, Any], filters: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    """Whether a Qualys or InsightVM row passes ``scan_coverage`` and ``last_seen_days`` (read client-side)."""
    wanted = {str(v).strip().lower() for v in _list(filters.get("scan_coverage")) if str(v).strip()}
    if wanted and not any(f"{row['source']}:{w}" in row.get("tags", []) for w in wanted):
        return False
    try:
        days = int(filters.get("last_seen_days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days <= 0:
        return True
    try:
        seen = datetime.fromisoformat(str(row.get("last_seen") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return seen >= (now or datetime.now(UTC)) - timedelta(days=days)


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
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, source)
    if integ is None:
        return None, not_connected_message(source)
    token = await it._get_token(db, str(integ.id), source, user_id=user_id)
    if not token:
        return None, no_token_message(source)
    return token, ""


async def connection_status(db: Any, user_id: str, source: str) -> tuple[bool, str, str]:
    """Whether *source* has an integration this administrator may read with (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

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
    from app.integrations.providers.tenable import (build_tenable_headers,
                                                    tenable_api_base)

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


async def list_qualys_hosts(token: str, *, client: Any = None) -> tuple[list[dict[str, Any]], str]:
    """Every host of the Qualys host list (``base_url||username||password``), or the error; never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.qualys import (build_qualys_headers,
                                                   qualys_api_base)
    from app.services.branding import get_cached_branding

    base_url, username, password = (p.strip() for p in parse_compound_token(token, 3, greedy_last=True))
    if not username or not password:
        return [], no_token_message(QUALYS)
    api = qualys_api_base(base_url)
    headers = build_qualys_headers(username, password, get_cached_branding().name)
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        hosts: list[dict[str, Any]] = []
        id_min = ""
        for _page in range(MAX_PAGES):
            params: dict[str, Any] = {
                "action": "list",
                "details": "All",
                "show_tags": "1",
                "show_cloud_tags": "0",
                "truncation_limit": QUALYS_PAGE,
            }
            if id_min:
                params["id_min"] = id_min
            resp, err = await safe_request(
                http,
                "get",
                f"{api}/api/2.0/fo/asset/host/",
                "Qualys",
                "read the host list",
                headers=headers,
                params=params,
                expected_statuses={401, 403},
            )
            if resp is not None and resp.status_code in (401, 403):
                return [], missing_scope_message(QUALYS, resp.status_code)
            if err or resp is None:
                return [], err or "Qualys: no answer"
            found, id_min, error = qualys_page(resp.text)
            if error:
                return [], error
            hosts.extend(found)
            if not id_min:
                return hosts, ""
        return [], f"Qualys: host list cut at {MAX_PAGES} pages"
    except Exception as exc:  # reported, never guessed
        logger.warning("Qualys host list read failed: %s", format_exception_message(exc))
        return [], f"{LABELS[QUALYS]}: {type(exc).__name__}"
    finally:
        if own:
            await http.__aexit__(None, None, None)


async def list_rapid7_assets(token: str, *, client: Any = None) -> tuple[list[Mapping[str, Any]], str]:
    """Every InsightVM asset (``base_url||api_key``), or the error; never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.rapid7 import (build_rapid7_headers,
                                                   rapid7_api_base)

    base_url, api_key = (p.strip() for p in parse_compound_token(token, 2))
    if not api_key:
        return [], no_token_message(RAPID7)
    api = rapid7_api_base(base_url)
    headers = build_rapid7_headers(api_key)
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        assets: list[Mapping[str, Any]] = []
        cursor = ""
        for _page in range(MAX_PAGES):
            params: dict[str, Any] = {"size": RAPID7_PAGE, **({"cursor": cursor} if cursor else {})}
            resp, err = await safe_request(
                http,
                "post",
                f"{api}/vm/v4/integration/assets",
                "Rapid7",
                "read the asset list",
                headers=headers,
                params=params,
                json={},
                expected_statuses={401, 403},
            )
            if resp is not None and resp.status_code in (401, 403):
                return [], missing_scope_message(RAPID7, resp.status_code)
            if err or resp is None:
                return [], err or "Rapid7: no answer"
            answer = resp.json() or {}
            data = answer.get("data") if isinstance(answer, Mapping) else None
            if not isinstance(data, list):
                return [], "Rapid7: asset page unreadable"
            rows = [r for r in data if isinstance(r, Mapping)]
            assets.extend(rows)
            metadata = answer.get("metadata")
            cursor = _text(metadata.get("cursor"), 400) if isinstance(metadata, Mapping) else ""
            if not cursor or not rows:
                return assets, ""
        return [], f"Rapid7: asset list cut at {MAX_PAGES} pages"
    except Exception as exc:  # reported, never guessed
        logger.warning("Rapid7 asset list read failed: %s", format_exception_message(exc))
        return [], f"{LABELS[RAPID7]}: {type(exc).__name__}"
    finally:
        if own:
            await http.__aexit__(None, None, None)


async def _listed(
    source: str, token: str, client: Any
) -> tuple[list[tuple[dict[str, Any], list[tuple[str, str]]]], str]:
    """The rows of a Qualys or InsightVM asset list with each row's tag groups, or the error."""
    if source == QUALYS:
        hosts, err = await list_qualys_hosts(token, client=client)
        pairs = [(qualys_row(h), [(g, n) for g, n in h.get("tags") or [] if g and n]) for h in hosts]
    else:
        assets, err = await list_rapid7_assets(token, client=client)
        pairs = [(rapid7_row(a), rapid7_groups(a)) for a in assets]
    return ([(row, groups) for row, groups in pairs if row], err)


async def read_assets(
    token: str,
    filters: Mapping[str, Any],
    *,
    limit: int,
    client: Any = None,
    sleep: Sleep = asyncio.sleep,
    source: str = TENABLE,
) -> EndpointRead:
    """The assets of *source* (Tenable with their installed software), ``limit`` rows at most."""
    result = EndpointRead()
    if source != TENABLE:
        listed, err = await _listed(source, token, client)
        if err:
            result.error = err
            return result
        kept_rows = [row for row, _groups in listed if row_matches(row, filters)]
        result.total = len(kept_rows)
        result.truncated = len(kept_rows) > limit
        result.rows = kept_rows[:limit]
        return result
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
    token: str,
    filters: Mapping[str, Any],
    *,
    limit: int,
    client: Any = None,
    sleep: Sleep = asyncio.sleep,
    source: str = TENABLE,
) -> GroupRead:
    """The scanner's tags as asset groups, each holding the asset ids it tags (#1556 model)."""
    from app.services.inventory.connectors.groups import (GroupRead, group_row,
                                                          matches_search)

    result = GroupRead()
    wanted = dict(filters)
    tagged: list[tuple[str, list[tuple[str, str]]]] = []
    if source == TENABLE:
        assets, err = await export_assets(token, {}, client=client, sleep=sleep)
        tagged = [(_text(a.get("id"), 64), tag_groups(a)) for a in assets]
    else:
        listed, err = await _listed(source, token, client)
        tagged = [(row["external_id"], groups) for row, groups in listed]
    if err:
        result.error = err
        return result
    names: dict[str, str] = {}
    members: dict[str, list[str]] = {}
    for asset_id, groups in tagged:
        for gid, name in groups:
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
        label = LABELS[source].split(" ")[0]
        row = group_row(source, f"{source}:tag:{gid}", f"{label} tag {names[gid]}", "", [f"{source}:tag"])
        result.rows.append(row)
        result.members[row["external_id"]] = list(dict.fromkeys(members.get(gid, [])))
    return result
