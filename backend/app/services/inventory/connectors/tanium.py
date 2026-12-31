# SPDX-License-Identifier: Apache-2.0

"""Tanium as an inventory source (#1556), read with the administrator's connected integration.

- assets: API Gateway GraphQL ``endpoints`` (name, serial, IP and MAC addresses, OS, domain, last seen)
  and their ``installedApplications`` (software with versions);
- groups: ``computerGroups``, members read with ``endpoints(filter: {memberOf: {name}})``: a filter-based
  group is stored as its resolved members at each run.

The mapping is pure (no I/O) and tested on recorded fixtures.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.failures import FailureKind, failure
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

TANIUM = "tanium"
LABEL = "Tanium"
ACCESS = SourceAccess(
    TANIUM,
    LABEL,
    scope="an API token with read access to the API Gateway (Endpoints)",
    group_scope="an API token with read access to the API Gateway (Computer groups, Endpoints)",
)
credential = ACCESS.credential

#: The fixed values of the filters of its assets (the API's own enumerations).
FILTER_VALUES: dict[str, tuple[str, ...]] = {
    "operating_system": ("Windows", "Linux", "Mac"),
    "last_seen_days": ("7", "30", "90"),
    "skip_software": ("true",),
}
#: The Gateway's ``first`` (max 500), smaller with the applications of each endpoint.
_PAGE = 200
_GROUPS_PAGE = 500
#: Installed applications kept per endpoint at most.
MAX_APPS_PER_DEVICE = 2000

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def endpoint_row(node: dict[str, Any]) -> dict[str, Any]:
    """A Tanium Gateway endpoint as an asset row with its identity keys and OS (source ``tanium``)."""
    raw_os = node.get("os")
    os_info: dict[str, Any] = raw_os if isinstance(raw_os, dict) else {}
    os_name = _text(os_info.get("name"), 80) or _text(os_info.get("platform"), 80)
    category, subcategory = taxonomy(os_name or _text(os_info.get("platform"), 80))
    name = _text(node.get("name")) or _text(node.get("id"))
    hostname, fqdn = _hostname_and_fqdn(name)
    domain = _text(node.get("domainName"), 200)
    if not fqdn and hostname and domain and "." in domain:
        fqdn = f"{hostname}.{domain}"[:255]
    platform = _text(os_info.get("platform"), 40).lower()
    return {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "server_from_os": server_from_os(subcategory, os_name),
        "tags": [f"os:{platform}"] if platform else [],
        "source": TANIUM,
        "external_id": _text(node.get("id")),
        "serial": _text(node.get("serialNumber")),
        "hostname": hostname,
        "fqdn": fqdn,
        "mac": mac_addresses(node.get("macAddresses")),
        "ip": ip_addresses(node.get("ipAddress"), node.get("ipAddresses")),
        "os_family": os_family(os_name or platform),
        "os_version": _text(os_info.get("generation"), 80) or _text(os_info.get("name"), 80),
        "last_seen": _seen(node.get("eidLastSeen")),
        "first_seen": _seen(node.get("eidFirstSeen")),
    }


def installed_software(apps: list[Any]) -> list[dict[str, Any]]:
    """Installed applications as software entries (``version`` ``unknown`` when none)."""
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for app in apps[:MAX_APPS_PER_DEVICE]:
        if not isinstance(app, dict):
            continue
        product = _text(app.get("name"), 300)
        if not product:
            continue
        version = _text(app.get("version"), 100) or "unknown"
        vendor = _text(app.get("vendor") or app.get("publisher"), 200)
        out.setdefault(
            (vendor.lower(), product.lower(), version.lower()),
            {"vendor": vendor, "product": product, "version": version},
        )
    return list(out.values())


def os_matches(row: dict[str, Any], filters: dict[str, Any]) -> bool:
    """Whether a row passes the operating system filter (read client-side: the Gateway filters on paths)."""
    wanted = {v.lower() for v in filter_values(filters, "operating_system")}
    if not wanted:
        return True
    platform = next((t.split(":", 1)[1] for t in row.get("tags") or [] if t.startswith("os:")), "")
    return platform in wanted


def computer_group_row(node: dict[str, Any]) -> dict[str, Any]:
    kind = _text(node.get("type"), 40).lower()
    return group_row(
        TANIUM, node.get("id"), node.get("name"), node.get("expression"), [f"tanium:{kind}"] if kind else []
    )


# ── Reading (I/O) ─────────────────────────────────────────────────────

ENDPOINTS_QUERY = (
    "query XtmInventoryEndpoints($first: Int, $after: Cursor, $apps: Boolean!) {\n"
    "  endpoints(first: $first, after: $after) {\n"
    "    totalRecords\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "    edges { node { id name serialNumber domainName ipAddress ipAddresses macAddresses\n"
    "      eidFirstSeen eidLastSeen\n"
    "      os { name platform generation }\n"
    "      installedApplications @include(if: $apps) { name version } } }\n"
    "  }\n"
    "}"
)


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """Endpoints and their installed applications through the API Gateway, paged (``limit`` at most)."""
    from app.integrations.providers.tanium import _GATEWAY_API, _headers, _parse

    result = EndpointRead()
    base_url, api_token = _parse(token)
    if not base_url or not api_token:
        result.error = ACCESS.no_token()
        return result
    since = seen_since(filters)
    apps = not bool(filters.get("skip_software"))
    async with ReadClient(client) as http_client:
        http = SourceHttp(http_client, ACCESS, _headers(api_token))
        after: str | None = None
        nodes: list[dict[str, Any]] = []
        try:
            while True:
                resp, err = await http.call(
                    "post",
                    f"{base_url}{_GATEWAY_API}",
                    json={
                        "query": ENDPOINTS_QUERY,
                        "variables": {"first": _PAGE, "after": after, "apps": apps},
                    },
                )
                if err:
                    result.error = err
                    return result
                body = resp.json() or {}
                if body.get("errors"):
                    result.error = f"{TANIUM}: {str(body['errors'])[:200]}"
                    return result
                page = (body.get("data") or {}).get("endpoints") or {}
                if result.total is None and isinstance(page.get("totalRecords"), int):
                    result.total = page["totalRecords"]
                nodes.extend(e["node"] for e in page.get("edges") or [] if isinstance(e, dict) and e.get("node"))
                info = page.get("pageInfo") or {}
                if len(nodes) >= limit:
                    result.truncated = bool(info.get("hasNextPage")) or len(nodes) > limit
                    nodes = nodes[:limit]
                    break
                if not info.get("hasNextPage") or not info.get("endCursor"):
                    break
                after = info["endCursor"]
        except Exception as exc:  # reported, never guessed
            logger.warning("Tanium inventory read failed: %s", format_exception_message(exc))
            result.error = failure(f"{TANIUM}: {type(exc).__name__}", exc)
            return result
    for node in nodes:
        row = endpoint_row(node)
        if not row["external_id"] or not os_matches(row, filters):
            continue
        if since and row["last_seen"] and row["last_seen"] < since:
            continue
        result.rows.append(row)
        if apps:
            software = installed_software(node.get("installedApplications") or [])
            result.software[row["external_id"]] = software
            result.software_rows += len(software)
    if result.total is None:
        result.total = len(nodes)
    return result


GROUPS_QUERY = (
    "query XtmInventoryGroups($first: Int, $after: Cursor) {\n"
    "  computerGroups(first: $first, after: $after) {\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "    edges { node { id name expression type } }\n"
    "  }\n"
    "}"
)
MEMBERS_QUERY = (
    "query XtmInventoryGroupMembers($first: Int, $after: Cursor, $name: String) {\n"
    "  endpoints(first: $first, after: $after, filter: {memberOf: {name: $name}}) {\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "    edges { node { id } }\n"
    "  }\n"
    "}"
)


async def _pages(
    http: Any, url: str, headers: dict[str, str], query: str, key: str, variables: dict[str, Any], limit: int
) -> tuple[list[dict[str, Any]], bool, str]:
    nodes: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        body, err = await group_answer(
            http,
            "POST",
            url,
            ACCESS,
            headers=headers,
            json={"query": query, "variables": {**variables, "first": _GROUPS_PAGE, "after": after}},
        )
        if err:
            return nodes, False, err
        if not isinstance(body, dict) or body.get("errors"):
            return nodes, False, f"{TANIUM}: {str((body or {}).get('errors'))[:200]}"
        page = (body.get("data") or {}).get(key) or {}
        nodes.extend(e["node"] for e in page.get("edges") or [] if isinstance(e, dict) and e.get("node"))
        info = page.get("pageInfo") or {}
        if len(nodes) >= limit:
            return nodes[:limit], bool(info.get("hasNextPage")) or len(nodes) > limit, ""
        if not info.get("hasNextPage") or not info.get("endCursor"):
            return nodes, False, ""
        after = info["endCursor"]


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    from app.integrations.providers.tanium import _GATEWAY_API, _headers, _parse

    result = GroupRead()
    base_url, api_token = _parse(token)
    if not base_url or not api_token:
        result.error = failure(
            f"{TANIUM}: no token for the Tanium integration: connect it again", FailureKind.NO_CREDENTIAL
        )
        return result
    url, headers = f"{base_url}{_GATEWAY_API}", _headers(api_token)
    async with ReadClient(client) as http:
        nodes, cut, err = await _pages(http, url, headers, GROUPS_QUERY, "computerGroups", {}, limit)
        if err:
            result.error = err
            return result
        result.truncated = cut
        for node in nodes:
            row = computer_group_row(node)
            if not row or not matches_search(row["name"], filters):
                continue
            result.rows.append(row)
            members, member_cut, err = await _pages(
                http, url, headers, MEMBERS_QUERY, "endpoints", {"name": row["name"]}, MAX_MEMBERS_PER_GROUP
            )
            if err or member_cut:
                result.members_unread.add(row["external_id"])
                continue
            result.members[row["external_id"]] = list(dict.fromkeys(str(m["id"]) for m in members if m.get("id")))
    result.total = len(result.rows)
    return result
