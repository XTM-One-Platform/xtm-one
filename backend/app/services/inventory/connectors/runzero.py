# SPDX-License-Identifier: Apache-2.0

"""runZero as an inventory source (#3929): every asset the console discovered, read-only.

One source of the ``assets`` section, read with the administrator's connected ``runzero``
integration (``base_url||api_token``, the agent tools' own credential):
``GET /api/v1.0/export/org/assets.json`` with the console's search syntax, and unless
``skip_software`` the software runZero fingerprinted on them (``export/org/software.json``),
stored on each asset as its software document.

One source of the ``asset_groups`` section too: each runZero site (a network scope with its own
scan settings) is a group, its members the assets the export places in it, so one connection
feeds assets, groups and software.

runZero discovers what no agent reports (unmanaged hosts, network gear, printers, cameras,
OT): each row fills the identity keys of ``organization_asset_identity`` (hostname, FQDN,
MAC, IP) so a device also read from an EDR, an MDM or a CMDB merges into one asset, and a
device runZero alone sees stays a row of its own. The mapping is pure (no I/O) and tested on
recorded export rows. Registered as a ``cmdb`` class source (asset discovery, no agent).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead,
                                                         _hostname_and_fqdn,
                                                         _mac, _text,
                                                         has_credential,
                                                         os_family)

if TYPE_CHECKING:
    from app.services.inventory.connectors.groups import GroupRead

logger = logging.getLogger(__name__)

RUNZERO = "runzero"
LABEL = "runZero"
REQUIRED_SCOPE = "an Organization API token (read access to the asset inventory)"
#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("search", "last_seen_days", "skip_software")
FILTER_VALUES: dict[str, tuple[str, ...]] = {"last_seen_days": ("7", "30", "90"), "skip_software": ("true",)}
#: The export fields read (the API answers every field without it).
EXPORT_FIELDS = (
    "id,names,addresses,macs,type,os,os_vendor,os_version,hw,alive,first_seen,last_seen,site_id,site_name,tags,domains"
)
#: The software export fields read.
SOFTWARE_FIELDS = "software_asset_id,software_vendor,software_product,software_version,software_cpe23"
#: Software entries kept per asset at most.
MAX_SOFTWARE_PER_ASSET = 2000
#: Assets read at most to build the site groups; a cut read leaves the stored memberships as they are.
MAX_GROUP_ASSETS = 20000

#: runZero's asset type (lower-cased) -> (category, subcategory) of the OpenAEV taxonomy.
TYPE_TAXONOMY: dict[str, tuple[str, str]] = {
    "server": ("host", "server"),
    "desktop": ("host", "workstation"),
    "laptop": ("host", "laptop"),
    "vm": ("host", "virtual_machine"),
    "virtual machine": ("host", "virtual_machine"),
    "hypervisor": ("host", "hypervisor"),
    "mainframe": ("host", "mainframe"),
    "thin client": ("host", "thin_client"),
    "router": ("network_device", "router"),
    "switch": ("network_device", "switch"),
    "firewall": ("network_device", "firewall"),
    "load balancer": ("network_device", "load_balancer"),
    "vpn": ("network_device", "vpn_gateway"),
    "wap": ("network_device", "wireless_ap"),
    "wireless access point": ("network_device", "wireless_ap"),
    "nas": ("network_device", "san_nas"),
    "san": ("network_device", "san_nas"),
    "network device": ("network_device", "network_other"),
    "bmc": ("network_device", "network_other"),
    "mobile": ("mobile_device", "smartphone"),
    "tablet": ("mobile_device", "tablet"),
    "printer": ("iot_ot_device", "printer_peripheral"),
    "ip camera": ("iot_ot_device", "ip_camera"),
    "camera": ("iot_ot_device", "ip_camera"),
    "media device": ("iot_ot_device", "media_device"),
    "plc": ("iot_ot_device", "plc"),
    "hmi": ("iot_ot_device", "hmi"),
    "rtu": ("iot_ot_device", "rtu"),
    "medical device": ("iot_ot_device", "medical_device"),
    "pos": ("iot_ot_device", "point_of_sale"),
    "iot": ("iot_ot_device", "iot_sensor"),
    "voip": ("iot_ot_device", "iot_sensor"),
}


# ── Mapping (no I/O) ──────────────────────────────────────────────────


def _epoch_iso(value: Any) -> str:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    return datetime.fromtimestamp(seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _list(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value] if value else []
    return [_text(v, 255) for v in items if _text(v, 255)]


def asset_taxonomy(asset_type: str) -> tuple[str, str]:
    """The taxonomy of a runZero asset type; an unknown type is a generic asset."""
    return TYPE_TAXONOMY.get((asset_type or "").strip().lower(), ("generic_asset", ""))


def asset_row(asset: dict[str, Any]) -> dict[str, Any]:
    """A runZero asset as an asset row with its identity keys (source ``runzero``); {} without an id."""
    asset_id = _text(asset.get("id"), 200)
    if not asset_id:
        return {}
    names = _list(asset.get("names"))
    ips = list(dict.fromkeys(_list(asset.get("addresses"))))[:10]
    fqdn_name = next((n for n in names if "." in n.strip(".")), "")
    hostname, fqdn = _hostname_and_fqdn(fqdn_name or (names[0] if names else ""))
    name = (names[0] if names else "") or (ips[0] if ips else "") or asset_id
    macs: list[str] = []
    for value in _list(asset.get("macs")):
        macs.extend(_mac(value.replace("-", ":")))
    asset_type = _text(asset.get("type"), 80)
    category, subcategory = asset_taxonomy(asset_type)
    os_name = _text(asset.get("os"), 80)
    tags = [f"runzero_type:{asset_type.lower()}"] if asset_type else []
    if site := _text(asset.get("site_name"), 80):
        tags.append(f"site:{site}")
    raw = asset.get("tags")
    raw_tags: dict[str, Any] = raw if isinstance(raw, dict) else {}
    tags.extend(f"{_text(k, 60)}:{_text(v, 60)}" if _text(v, 60) else _text(k, 60) for k, v in raw_tags.items() if k)
    alive = asset.get("alive")
    return {
        "name": name[:200],
        "category": category,
        "subcategory": subcategory,
        "source": RUNZERO,
        "external_id": asset_id,
        "hostname": hostname,
        "fqdn": fqdn,
        "mac": list(dict.fromkeys(m.lower() for m in macs))[:10],
        "ip": ips,
        "os_family": os_family(os_name) if os_name else "",
        "os_version": _text(asset.get("os_version"), 80),
        "last_seen": _epoch_iso(asset.get("last_seen")),
        "status": "" if alive is None else ("active" if alive else "inactive"),
        "tags": list(dict.fromkeys(t for t in tags if t))[:50],
    }


def site_group_row(asset: dict[str, Any]) -> dict[str, Any]:
    """The runZero site of an asset as an ``asset_groups`` row (source ``runzero``); {} without a site."""
    site_id = _text(asset.get("site_id"), 100)
    name = _text(asset.get("site_name"), 200)
    if not site_id and not name:
        return {}
    key = site_id or name.lower()
    return {
        "name": name or site_id,
        "description": "",
        "source": RUNZERO,
        "external_id": f"runzero:site:{key}"[:200],
        "tags": ["runzero:site"],
    }


def software_by_asset(records: list[dict[str, Any]], kept: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Software export rows per asset id as software entries (``version`` ``unknown`` when none).

    Only the assets in *kept* (the rows the read answered); one entry per vendor, product and version.
    """
    out: dict[str, dict[tuple[str, str, str], dict[str, Any]]] = {}
    for record in records:
        asset_id = _text(record.get("software_asset_id"), 200)
        product = _text(record.get("software_product"), 300)
        if not asset_id or asset_id not in kept or not product:
            continue
        found = out.setdefault(asset_id, {})
        if len(found) >= MAX_SOFTWARE_PER_ASSET:
            continue
        vendor = _text(record.get("software_vendor"), 200)
        version = _text(record.get("software_version"), 100) or "unknown"
        entry: dict[str, Any] = {"vendor": vendor, "product": product, "version": version}
        if cpe := _text(record.get("software_cpe23"), 500):
            entry["cpe"] = cpe
        found.setdefault((vendor.lower(), product.lower(), version.lower()), entry)
    return {asset: list(entries.values()) for asset, entries in out.items()}


def search_query(filters: dict[str, Any]) -> str:
    """The console search of a read: the administrator's query as typed (empty: every asset)."""
    return _text(filters.get("search"), 500)


def last_seen_cutoff(filters: dict[str, Any], *, now: datetime | None = None) -> int:
    """The epoch before which an asset is left out (0: any time)."""
    try:
        days = int(filters.get("last_seen_days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days <= 0:
        return 0
    return int((now or datetime.now(UTC)).timestamp()) - days * 86400


def missing_scope_message(status: int) -> str:
    return f"{LABEL} refused the read (HTTP {status}): the connected integration needs {REQUIRED_SCOPE}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the runZero integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, RUNZERO)
    if integ is None:
        return None, not_connected_message()
    token = await it._get_token(db, str(integ.id), RUNZERO, user_id=user_id)
    if not token:
        return None, no_token_message()
    return token, ""


async def connection_status(db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether runZero has an integration this administrator may read with (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, RUNZERO)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


def _split_token(token: str) -> tuple[str, str]:
    """The console URL (empty: the cloud console) and the API token of the compound credential."""
    from app.integrations.http import parse_compound_token

    if "||" in (token or ""):
        base_url, api_token = parse_compound_token(token or "", 2, greedy_last=True)
    else:
        base_url, api_token = "", token
    return (base_url or "").strip(), (api_token or "").strip()


async def _export(
    http_client: Any, base_url: str, api_token: str, path: str, params: dict[str, str]
) -> tuple[Any, str]:
    """One export call: its JSON body, or the error that stopped it (a refusal names the scope)."""
    from app.integrations.http import safe_request
    from app.integrations.providers.runzero import (build_runzero_headers,
                                                    runzero_base_url)

    resp, err = await safe_request(
        http_client,
        "get",
        f"{runzero_base_url(base_url)}/api/v1.0/export/org/{path}",
        LABEL,
        "read the runZero inventory",
        headers=build_runzero_headers(api_token),
        params=params,
        expected_statuses={401, 403},
    )
    if resp is not None and resp.status_code in (401, 403):
        return None, missing_scope_message(resp.status_code)
    if err or resp is None:
        return None, err or f"{RUNZERO}: no answer"
    return resp.json(), ""


async def read_assets(
    token: str,
    filters: dict[str, Any],
    *,
    limit: int,
    client: Any = None,
    raw: list[dict[str, Any]] | None = None,
) -> EndpointRead:
    """Every asset of the organization's export (``limit`` at most) and, unless ``skip_software``, its software.

    A refused asset read fails the read whole; a failed software read keeps the assets and marks their
    software unread, so the stored software stays. *raw*, when given, receives the export row of each kept row.
    """
    result = EndpointRead()
    base_url, api_token = _split_token(token)
    if not api_token:
        result.error = no_token_message()
        return result
    params = {"fields": EXPORT_FIELDS}
    if query := search_query(filters):
        params["search"] = query
    cutoff = last_seen_cutoff(filters)
    software_wanted = not bool(filters.get("skip_software"))
    try:
        async with _client(client) as http_client:
            body, error = await _export(http_client, base_url, api_token, "assets.json", params)
            if error:
                result.error = error
                return result
            assets = [a for a in body if isinstance(a, dict)] if isinstance(body, list) else []
            kept = 0
            for asset in assets:
                try:
                    seen = int(asset.get("last_seen") or 0)
                except (TypeError, ValueError):
                    seen = 0
                if cutoff and seen and seen < cutoff:
                    continue
                row = asset_row(asset)
                if not row:
                    continue
                kept += 1
                if len(result.rows) < limit:
                    result.rows.append(row)
                    if raw is not None:
                        raw.append(asset)
            result.total = kept
            result.truncated = kept > len(result.rows)
            if software_wanted and result.rows:
                ids = {r["external_id"] for r in result.rows}
                soft, soft_error = await _export(
                    http_client, base_url, api_token, "software.json", {"fields": SOFTWARE_FIELDS}
                )
                if soft_error:
                    result.software_unread = ids
                    result.software_error = soft_error
                else:
                    records = [s for s in soft if isinstance(s, dict)] if isinstance(soft, list) else []
                    result.software = software_by_asset(records, ids)
                    result.software_rows = sum(len(v) for v in result.software.values())
    except Exception as exc:  # reported, never guessed
        logger.warning("runZero inventory read failed: %s", format_exception_message(exc))
        return EndpointRead(error=f"{RUNZERO}: {type(exc).__name__}")
    return result


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    """The runZero sites as asset groups, the assets each one holds as members (#3929)."""
    from app.services.inventory.connectors.groups import (GroupRead,
                                                          matches_search)

    result = GroupRead()
    assets: list[dict[str, Any]] = []
    read = await read_assets(token, {"skip_software": "true"}, limit=MAX_GROUP_ASSETS, client=client, raw=assets)
    if read.error:
        result.error = read.error
        return result
    groups: dict[str, dict[str, Any]] = {}
    members: dict[str, list[str]] = {}
    for asset, row in zip(assets, read.rows, strict=False):
        group = site_group_row(asset)
        if not group or not matches_search(group["name"], filters):
            continue
        groups.setdefault(group["external_id"], group)
        members.setdefault(group["external_id"], []).append(row["external_id"])
    rows = sorted(groups.values(), key=lambda g: g["name"].casefold())
    result.total = len(rows)
    result.truncated = len(rows) > limit
    for group in rows[:limit]:
        result.rows.append(group)
        if read.truncated:
            # A cut asset read leaves the stored memberships as they are.
            result.members_unread.add(group["external_id"])
        else:
            result.members[group["external_id"]] = list(dict.fromkeys(members[group["external_id"]]))
    return result


class _client:  # noqa: N801 - an async context manager named for its use
    """The egress client of a read, or the one a test passes (left open)."""

    def __init__(self, client: Any) -> None:
        self._given = client
        self._own: Any = None

    async def __aenter__(self) -> Any:
        if self._given is not None:
            return self._given
        from app.core.egress import egress_client

        self._own = egress_client(timeout=120)
        return await self._own.__aenter__()

    async def __aexit__(self, *exc: Any) -> None:
        if self._own is not None:
            await self._own.__aexit__(*exc)
