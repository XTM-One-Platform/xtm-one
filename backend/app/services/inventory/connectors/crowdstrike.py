# SPDX-License-Identifier: Apache-2.0

"""CrowdStrike Falcon as an inventory source (#1556), read with the administrator's connected integration.

- assets: ``/devices/queries/devices-scroll/v1`` then ``/devices/entities/devices/v2`` (hosts, AID, OS,
  serial, local IP, MAC, last seen);
- groups: the host groups (``/devices/combined/host-groups/v1``), members from
  ``/devices/queries/host-group-members/v1`` (static and dynamic groups alike).

The mapping is pure (no I/O) and tested on recorded fixtures.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.failures import failure
from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (
    EndpointRead,
    _hostname_and_fqdn,
    _seen,
    _text,
    os_family,
    server_from_os,
    taxonomy,
)
from app.services.inventory.connectors.source_access import (
    MAX_MEMBERS_PER_GROUP,
    GroupRead,
    ReadClient,
    SourceAccess,
    SourceHttp,
    filter_values,
    group_answer,
    group_row,
    ip_addresses,
    mac_addresses,
    matches_search,
    seen_since,
)

logger = logging.getLogger(__name__)

CROWDSTRIKE = "crowdstrike"
LABEL = "CrowdStrike Falcon"
ACCESS = SourceAccess(
    CROWDSTRIKE,
    LABEL,
    scope="an API client with the Hosts: Read scope",
    group_scope="an API client with the Host groups: Read and Hosts: Read scopes",
)
credential = ACCESS.credential

#: The fixed values of the filters of its assets (the API's own enumerations).
FILTER_VALUES: dict[str, tuple[str, ...]] = {
    "platform": ("Windows", "Mac", "Linux"),
    "last_seen_days": ("7", "30", "90"),
}
#: The scroll's ``limit`` (max 5000), the details asked per call, the groups and members per page.
_PAGE = 1000
_DETAILS = 100
_GROUPS_PAGE = 500

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def host_row(host: dict[str, Any]) -> dict[str, Any]:
    """A Falcon host as an asset row (source ``crowdstrike``), its AID as external id."""
    os_name = _text(host.get("os_product_name"), 80) or _text(host.get("platform_name"), 80)
    product_type = _text(host.get("product_type_desc"), 40)
    category, subcategory = taxonomy(os_name)
    is_server = product_type.lower() == "server"
    if category == "host" and is_server:
        subcategory = "server"
    name = _text(host.get("hostname")) or _text(host.get("device_id"))
    hostname, fqdn = _hostname_and_fqdn(name)
    domain = _text(host.get("machine_domain"), 200)
    if not fqdn and hostname and domain and "." in domain:
        fqdn = f"{hostname}.{domain}"[:255]
    tags = [f"os:{_text(host.get('platform_name'), 40).lower()}"] if host.get("platform_name") else []
    for tag in host.get("tags") or []:
        text = _text(tag, 60)
        if text:
            tags.append(text.lower().replace("falconsensor", "falcon"))
    return {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "server_from_os": server_from_os(subcategory, os_name, stated=is_server),
        "tags": list(dict.fromkeys(tags))[:50],
        "source": CROWDSTRIKE,
        "external_id": _text(host.get("device_id")),
        "serial": _text(host.get("serial_number")),
        "hostname": hostname,
        "fqdn": fqdn,
        "mac": mac_addresses(host.get("mac_address")),
        "ip": ip_addresses(host.get("local_ip"), host.get("external_ip")),
        "os_family": os_family(_text(host.get("platform_name"), 80) or os_name),
        "os_version": _text(host.get("os_version"), 80),
        "os_build": _text(host.get("os_build"), 80),
        "last_seen": _seen(host.get("last_seen")),
        "first_seen": _seen(host.get("first_seen")),
    }


def falcon_filter(filters: dict[str, Any], *, since_iso: str = "") -> str:
    """The FQL filter of a Falcon host read (every filter given, ANDed); empty when none."""
    from app.integrations.providers.crowdstrike import _fql_quote

    parts: list[str] = []
    platforms = filter_values(filters, "platform")
    if platforms:
        parts.append("platform_name:[" + ",".join(f"'{_fql_quote(p)}'" for p in platforms) + "]")
    if since_iso:
        parts.append(f"last_seen:>='{since_iso}'")
    raw = _text(filters.get("filter_query"), 500)
    if raw:
        parts.append(f"({raw})")
    return "+".join(parts)


def host_group_row(group: dict[str, Any]) -> dict[str, Any]:
    kind = _text(group.get("group_type"), 40).lower()
    return group_row(
        CROWDSTRIKE, group.get("id"), group.get("name"), group.get("description"), [f"falcon:{kind}"] if kind else []
    )


# ── Reading (I/O) ─────────────────────────────────────────────────────


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """Falcon hosts: the scroll query for their AIDs, then their details 100 at a time (``limit`` at most)."""
    from app.integrations.http import parse_compound_token
    from app.integrations.providers.crowdstrike import _DEFAULT_BASE_URL, _headers, _request_token_with_ttl
    from app.integrations.providers.crowdstrike import client as falcon

    result = EndpointRead()
    base_url, client_id, client_secret = parse_compound_token(token, 3)
    base_url = (base_url or _DEFAULT_BASE_URL).rstrip("/")
    bearer, _ttl = await _request_token_with_ttl(base_url, client_id, client_secret)
    if not bearer:
        result.error = ACCESS.refused(401)
        return result
    fql = falcon_filter(filters, since_iso=seen_since(filters))
    async with ReadClient(client) as http_client:
        http = SourceHttp(http_client, ACCESS, _headers(bearer))
        ids: list[str] = []
        offset = ""
        try:
            while True:
                params: dict[str, Any] = {"limit": _PAGE, "sort": "device_id.asc"}
                if fql:
                    params["filter"] = fql
                if offset:
                    params["offset"] = offset
                resp, err = await http.call("get", f"{base_url}/devices/queries/devices-scroll/v1", params=params)
                if err:
                    result.error = err
                    return result
                body = resp.json() or {}
                ids.extend(str(i) for i in body.get("resources") or [] if i)
                pagination = (body.get("meta") or {}).get("pagination") or {}
                if result.total is None and isinstance(pagination.get("total"), int):
                    result.total = pagination["total"]
                offset = str(pagination.get("offset") or "")
                if len(ids) >= limit:
                    result.truncated = len(ids) > limit or bool(offset and (result.total or 0) > limit)
                    ids = ids[:limit]
                    break
                if not offset or not body.get("resources"):
                    break
            for start in range(0, len(ids), _DETAILS):
                resp, err = await http.call(
                    "post",
                    f"{base_url}{falcon.DEVICES}",
                    json={"ids": ids[start : start + _DETAILS]},
                )
                if err:
                    result.error = err
                    return result
                for host in (resp.json() or {}).get("resources") or []:
                    if isinstance(host, dict) and host.get("device_id"):
                        result.rows.append(host_row(host))
        except Exception as exc:  # reported, never guessed
            logger.warning("CrowdStrike inventory read failed: %s", format_exception_message(exc))
            result.error = failure(f"{CROWDSTRIKE}: {type(exc).__name__}", exc)
            return result
    if result.total is None:
        result.total = len(ids)
    return result


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    from app.integrations.http import parse_compound_token
    from app.integrations.providers.crowdstrike import _DEFAULT_BASE_URL, _headers, _request_token_with_ttl
    from app.integrations.providers.crowdstrike import client as falcon

    result = GroupRead()
    base_url, client_id, client_secret = parse_compound_token(token, 3)
    base_url = (base_url or _DEFAULT_BASE_URL).rstrip("/")
    bearer, _ttl = await _request_token_with_ttl(base_url, client_id, client_secret)
    if not bearer:
        result.error = ACCESS.groups_refused(401)
        return result
    headers = _headers(bearer)
    async with ReadClient(client) as http:
        groups: list[dict[str, Any]] = []
        offset = 0
        while len(groups) < limit:
            body, err = await group_answer(
                http,
                "GET",
                f"{base_url}{falcon.HOST_GROUPS}",
                ACCESS,
                headers=headers,
                params={"limit": _GROUPS_PAGE, "offset": offset},
            )
            if err:
                result.error = err
                return result
            page = [g for g in (body or {}).get("resources") or [] if isinstance(g, dict)]
            groups.extend(page)
            total = (((body or {}).get("meta") or {}).get("pagination") or {}).get("total")
            offset += len(page)
            if not page or (isinstance(total, int) and offset >= total):
                break
        result.truncated = len(groups) > limit
        for group in groups[:limit]:
            row = host_group_row(group)
            if not row or not matches_search(row["name"], filters):
                continue
            result.rows.append(row)
            ids, unread = await _members(http, base_url, headers, row["external_id"])
            if unread:
                result.members_unread.add(row["external_id"])
                continue
            result.members[row["external_id"]] = ids
    result.total = len(result.rows)
    return result


async def _members(http: Any, base_url: str, headers: dict[str, str], group_id: str) -> tuple[list[str], bool]:
    ids: list[str] = []
    offset = 0
    while True:
        body, err = await group_answer(
            http,
            "GET",
            f"{base_url}/devices/queries/host-group-members/v1",
            ACCESS,
            headers=headers,
            params={"id": group_id, "limit": _GROUPS_PAGE, "offset": offset},
        )
        if err:
            return ids, True
        page = [str(i) for i in (body or {}).get("resources") or [] if i]
        ids.extend(page)
        if len(ids) > MAX_MEMBERS_PER_GROUP:
            return ids, True
        total = (((body or {}).get("meta") or {}).get("pagination") or {}).get("total")
        offset += len(page)
        if not page or (isinstance(total, int) and offset >= total):
            return list(dict.fromkeys(ids)), False
