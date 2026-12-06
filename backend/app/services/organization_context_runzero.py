# SPDX-License-Identifier: Apache-2.0

"""runZero as an inventory source (#3929): every asset the console discovered, read-only.

One source of the ``assets`` section, read with the administrator's connected ``runzero``
integration (``base_url||api_token``, the agent tools' own credential):
``GET /api/v1.0/export/org/assets.json`` with the console's search syntax.

runZero discovers what no agent reports (unmanaged hosts, network gear, printers, cameras,
OT): each row fills the identity keys of ``organization_asset_identity`` (hostname, FQDN,
MAC, IP) so a device also read from an EDR, an MDM or a CMDB merges into one asset, and a
device runZero alone sees stays a row of its own. The mapping is pure (no I/O) and tested on
recorded export rows. Registered as a ``cmdb`` class source (asset discovery, no agent).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message
from app.services.organization_context_microsoft import (
    REASON_NO_TOKEN,
    REASON_NOT_CONNECTED,
    EndpointRead,
    _hostname_and_fqdn,
    _mac,
    _text,
    has_credential,
    os_family,
)

logger = logging.getLogger(__name__)

RUNZERO = "runzero"
LABEL = "runZero"
REQUIRED_SCOPE = "an Organization API token (read access to the asset inventory)"
#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("search", "last_seen_days")
FILTER_VALUES: dict[str, tuple[str, ...]] = {"last_seen_days": ("7", "30", "90")}
#: The export fields read (the API answers every field without it).
EXPORT_FIELDS = (
    "id,names,addresses,macs,type,os,os_vendor,os_version,hw,alive,first_seen,last_seen,site_name,tags,domains"
)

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
    from app.services.organization_context_microsoft import _integration

    integ = await _integration(db, user_id, RUNZERO)
    if integ is None:
        return None, not_connected_message()
    token = await it._get_token(db, str(integ.id), RUNZERO, user_id=user_id)
    if not token:
        return None, no_token_message()
    return token, ""


async def connection_status(db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether runZero has an integration this administrator may read with (no API call)."""
    from app.services.organization_context_microsoft import _integration

    integ = await _integration(db, user_id, RUNZERO)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """Every asset of the organization's export (``limit`` at most); a refusal fails the read whole."""
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.runzero import build_runzero_headers, runzero_base_url

    result = EndpointRead()
    if "||" in (token or ""):
        base_url, api_token = parse_compound_token(token or "", 2, greedy_last=True)
    else:
        base_url, api_token = "", token
    api_token = (api_token or "").strip()
    if not api_token:
        result.error = no_token_message()
        return result
    url = f"{runzero_base_url(base_url or '')}/api/v1.0/export/org/assets.json"
    params = {"fields": EXPORT_FIELDS}
    if query := search_query(filters):
        params["search"] = query
    cutoff = last_seen_cutoff(filters)
    try:
        async with _client(client) as http_client:
            resp, err = await safe_request(
                http_client,
                "get",
                url,
                LABEL,
                "read the runZero inventory",
                headers=build_runzero_headers(api_token),
                params=params,
                expected_statuses={401, 403},
            )
        if resp is not None and resp.status_code in (401, 403):
            result.error = missing_scope_message(resp.status_code)
            return result
        if err or resp is None:
            result.error = err or f"{RUNZERO}: no answer"
            return result
        body = resp.json()
    except Exception as exc:  # reported, never guessed
        logger.warning("runZero inventory read failed: %s", format_exception_message(exc))
        result.error = f"{RUNZERO}: {type(exc).__name__}"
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
    result.total = kept
    result.truncated = kept > len(result.rows)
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
