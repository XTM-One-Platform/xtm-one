# SPDX-License-Identifier: Apache-2.0

"""The ServiceNow CMDB as an inventory source (#1556), read with the administrator's connected integration.

- assets: the Table API on one hardware class (``cmdb_ci_computer`` by default: servers, workstations,
  laptops), with serial, hostname, FQDN, IP, MAC, owner and environment;
- groups: business services (``cmdb_ci_service``), the CMDB's own grouping of the hardware that serves a
  business function; members are the hardware CIs a ``cmdb_rel_ci`` relationship names as direct children.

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
)

logger = logging.getLogger(__name__)

SERVICENOW = "servicenow"
LABEL = "ServiceNow"
ACCESS = SourceAccess(
    SERVICENOW,
    LABEL,
    scope="a user with the itil or cmdb_read role (read on the CMDB tables)",
    group_scope="a user with the cmdb_read role (cmdb_ci_service and cmdb_rel_ci)",
)
credential = ACCESS.credential

#: The fixed values of the filters of its assets (the API's own enumerations).
FILTER_VALUES: dict[str, tuple[str, ...]] = {
    "ci_class": ("cmdb_ci_computer", "cmdb_ci_server", "cmdb_ci_hardware", "cmdb_ci_netgear"),
    # The operational_status choice values: 1 Operational, 2 Non-Operational ... 6 Retired.
    "operational_status": ("1", "2", "3", "4", "5", "6"),
}
#: The CI classes a read may name (a free table name is refused: the CMDB hardware tree only).
CI_CLASSES: frozenset[str] = frozenset(FILTER_VALUES["ci_class"])
#: ``sysparm_limit``, and the services asked per relationship query.
_PAGE = 500
_IN_CHUNK = 100

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def _sys_id(value: Any) -> str:
    """A field's stored value (a sys_id, a UTC date), read whole or from a ``sysparm_display_value=all`` pair."""
    if isinstance(value, dict):
        return _text(value.get("value"), 64)
    return _text(value, 64)


def _display(value: Any, limit: int = 200) -> str:
    """A field read with ``sysparm_display_value=all``: its display value, else its value."""
    if isinstance(value, dict):
        return _text(value.get("display_value") or value.get("value"), limit)
    return _text(value, limit)


#: Its environment choice values -> the profile's environments.
_ENVIRONMENTS: dict[str, str] = {
    "production": "production",
    "prod": "production",
    "staging": "staging",
    "development": "development",
    "dev": "development",
    "test": "test",
    "qa": "test",
    "uat": "test",
}


def ci_row(ci: dict[str, Any], *, ci_class: str = "cmdb_ci_computer") -> dict[str, Any]:
    """A CMDB hardware CI as an asset row (source ``servicenow``), its sys_id as external id."""
    os_name = _display(ci.get("os"))
    cls = _sys_id(ci.get("sys_class_name")) or ci_class
    if cls in ("cmdb_ci_netgear", "cmdb_ci_ip_router", "cmdb_ci_ip_switch", "cmdb_ci_ip_firewall"):
        category, subcategory = "network_device", ""
    else:
        category, subcategory = taxonomy(os_name)
        if category == "generic_asset" and cls.endswith("_server"):
            category, subcategory = "host", "server"
    name = _display(ci.get("name")) or _display(ci.get("sys_id"))
    fqdn = _display(ci.get("fqdn")).rstrip(".")[:255]
    host = _display(ci.get("host_name")) or (fqdn.split(".", 1)[0] if fqdn else "")
    hostname, derived = _hostname_and_fqdn(host or name)
    environment = _ENVIRONMENTS.get(_display(ci.get("environment")).lower(), "")
    row: dict[str, Any] = {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "server_from_os": server_from_os(subcategory, os_name, stated=cls.endswith("_server")),
        "tags": [f"ci_class:{cls}"] if cls else [],
        "source": SERVICENOW,
        "external_id": _sys_id(ci.get("sys_id")),
        "serial": _display(ci.get("serial_number")),
        "hostname": hostname,
        "fqdn": fqdn or derived,
        "mac": mac_addresses(_display(ci.get("mac_address"))),
        "ip": ip_addresses(_display(ci.get("ip_address"))),
        "os_family": os_family(os_name),
        "os_version": _display(ci.get("os_version"))[:80],
        # The stored value (UTC), never the display one: that is in the reading user's time zone and date format (#7460).
        "last_seen": _seen(_sys_id(ci.get("last_discovered"))),
        "first_seen": _seen(_sys_id(ci.get("first_discovered"))),
    }
    owner = _display(ci.get("owned_by")) or _display(ci.get("managed_by"))
    if owner:
        # A CMDB's owned_by or managed_by is the accountable person (#5583): the asset owner.
        row["asset_owner"] = owner[:200]
    if environment:
        row["environment"] = environment
    return row


def ci_query(filters: dict[str, Any]) -> str:
    """The ``sysparm_query`` of a CMDB read: install status not retired, the filters given, a stable order."""
    parts = ["install_status!=7"]
    statuses = filter_values(filters, "operational_status")
    if statuses:
        parts.append("operational_statusIN" + ",".join(s for s in statuses if s.isdigit()))
    raw = _text(filters.get("query"), 500)
    if raw:
        parts.append(raw)
    parts.append("ORDERBYsys_id")
    return "^".join(parts)


def ci_class_of(filters: dict[str, Any]) -> str:
    """The CI class to read: one of :data:`CI_CLASSES`, ``cmdb_ci_computer`` otherwise."""
    value = _text(filters.get("ci_class"), 80)
    return value if value in CI_CLASSES else "cmdb_ci_computer"


def service_group_row(service: dict[str, Any]) -> dict[str, Any]:
    return group_row(
        SERVICENOW,
        _sys_id(service.get("sys_id")),
        _display(service.get("name")),
        _display(service.get("short_description"), 1000),
        ["servicenow:business_service"],
    )


# ── Reading (I/O) ─────────────────────────────────────────────────────

CI_FIELDS = (
    "sys_id,name,sys_class_name,serial_number,host_name,fqdn,ip_address,mac_address,os,os_version,"
    "owned_by,managed_by,environment,first_discovered,last_discovered"
)


async def read_assets(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """Hardware CIs of one CMDB class through the Table API, paged by offset (``limit`` at most)."""
    from app.integrations.providers.servicenow._common import (
        build_servicenow_headers,
        parse_servicenow_token,
        table_url,
        total_count,
    )

    result = EndpointRead()
    base_url, username, password = parse_servicenow_token(token)
    if not base_url or not username:
        result.error = ACCESS.no_token()
        return result
    ci_class = ci_class_of(filters)
    query = ci_query(filters)
    async with ReadClient(client) as http_client:
        http = SourceHttp(http_client, ACCESS, build_servicenow_headers(username, password))
        offset = 0
        try:
            while offset < limit:
                size = min(_PAGE, limit - offset)
                resp, err = await http.call(
                    "get",
                    table_url(base_url, ci_class),
                    params={
                        "sysparm_query": query,
                        "sysparm_fields": CI_FIELDS,
                        "sysparm_display_value": "all",
                        "sysparm_exclude_reference_link": "true",
                        "sysparm_limit": size,
                        "sysparm_offset": offset,
                    },
                )
                if err:
                    result.error = err
                    return result
                if result.total is None:
                    result.total = total_count(resp)
                rows = (resp.json() or {}).get("result") or []
                for ci in rows:
                    if isinstance(ci, dict):
                        row = ci_row(ci, ci_class=ci_class)
                        if row["external_id"]:
                            result.rows.append(row)
                offset += len(rows)
                if len(rows) < size or (result.total is not None and offset >= result.total):
                    break
        except Exception as exc:  # reported, never guessed
            logger.warning("ServiceNow inventory read failed: %s", format_exception_message(exc))
            result.error = failure(f"{SERVICENOW}: {type(exc).__name__}", exc)
            return result
    if result.total is None:
        result.total = len(result.rows)
    result.truncated = result.total > len(result.rows) if result.total is not None else False
    return result


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    from app.integrations.providers.servicenow._common import (
        build_servicenow_headers,
        parse_servicenow_token,
        table_url,
    )

    result = GroupRead()
    base_url, username, password = parse_servicenow_token(token)
    if not base_url or not username:
        result.error = failure(
            f"{SERVICENOW}: no token for the ServiceNow integration: connect it again", FailureKind.NO_CREDENTIAL
        )
        return result
    headers = build_servicenow_headers(username, password)
    search = str(filters.get("search") or "").strip().replace("^", "")[:100]
    query = "operational_status!=6" + (f"^nameLIKE{search}" if search else "")
    async with ReadClient(client) as http:
        services: list[dict[str, Any]] = []
        offset = 0
        while len(services) < limit + 1:
            body, err = await group_answer(
                http,
                "GET",
                table_url(base_url, "cmdb_ci_service"),
                ACCESS,
                headers=headers,
                params={
                    "sysparm_query": query,
                    "sysparm_fields": "sys_id,name,short_description",
                    "sysparm_display_value": "all",
                    "sysparm_exclude_reference_link": "true",
                    "sysparm_limit": _PAGE,
                    "sysparm_offset": offset,
                },
            )
            if err:
                result.error = err
                return result
            page = [s for s in (body or {}).get("result") or [] if isinstance(s, dict)]
            services.extend(page)
            offset += len(page)
            if len(page) < _PAGE:
                break
        result.truncated = len(services) > limit
        rows = [r for r in (service_group_row(s) for s in services[:limit]) if r]
        result.rows = rows
        members: dict[str, list[str]] = {r["external_id"]: [] for r in rows}
        ids = list(members)
        for start in range(0, len(ids), _IN_CHUNK):
            chunk = ids[start : start + _IN_CHUNK]
            rel_offset = 0
            while True:
                body, err = await group_answer(
                    http,
                    "GET",
                    table_url(base_url, "cmdb_rel_ci"),
                    ACCESS,
                    headers=headers,
                    params={
                        "sysparm_query": f"parentIN{','.join(chunk)}^child.sys_class_nameINSTANCEOFcmdb_ci_hardware",
                        "sysparm_fields": "parent,child",
                        "sysparm_exclude_reference_link": "true",
                        "sysparm_limit": _PAGE,
                        "sysparm_offset": rel_offset,
                    },
                )
                if err:
                    result.members_unread.update(chunk)
                    break
                page = [r for r in (body or {}).get("result") or [] if isinstance(r, dict)]
                for rel in page:
                    parent, child = _sys_id(rel.get("parent")), _sys_id(rel.get("child"))
                    if parent in members and child:
                        members[parent].append(child)
                rel_offset += len(page)
                if len(page) < _PAGE:
                    break
        for gid, children in members.items():
            if gid in result.members_unread:
                continue
            kept = list(dict.fromkeys(children))
            if len(kept) > MAX_MEMBERS_PER_GROUP:
                result.members_unread.add(gid)
                continue
            result.members[gid] = kept
    result.total = len(result.rows)
    return result
