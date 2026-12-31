# SPDX-License-Identifier: Apache-2.0

"""Qualys VMDR as an inventory source (#3928, slice 2b).

Reads the host list, read-only and without its vulnerabilities (``GET /api/2.0/fo/asset/host/`` with
``details=All`` and ``show_tags=1``, every page by the ``id_min`` of its truncation warning, parsed with
defusedxml): each host a row (:mod:`scanner_rows`), its tags the asset groups. The list carries no
installed software. The mapping is pure and tested on recorded pages.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from app.core.failures import failure
from app.core.utils import format_exception_message
from app.integrations.providers.qualys import client as vmdr
from app.services.ctem.sources.scanner_findings import CutReadError
from app.services.inventory.connectors.microsoft import EndpointRead, _seen, _text
from app.services.inventory.connectors.scanner_rows import (
    COVERAGE_FILTER_VALUES,
    MAX_PAGES,
    TagGroups,
    listed_assets,
    scanner_row,
    strings,
    tag_groups_read,
)
from app.services.inventory.connectors.source_access import GroupRead, SourceAccess

logger = logging.getLogger(__name__)

QUALYS = "qualys"
LABEL = "Qualys"
ACCESS = SourceAccess(QUALYS, LABEL, scope="a user with API access and the hosts in its scope (Reader role or higher)")
credential = ACCESS.credential

FILTER_VALUES: dict[str, tuple[str, ...]] = dict(COVERAGE_FILTER_VALUES)
#: The name its tag groups open with.
GROUP_LABEL = LABEL
#: Hosts asked per page (``truncation_limit``).
PAGE = 1000

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def coverage(host: Mapping[str, Any]) -> str:
    """How it sees a host: its Cloud Agent, a credentialed (authenticated) scan, or a network scan only."""
    if str(host.get("tracking_method") or "").strip().upper() == "AGENT":
        return "agent"
    if host.get("last_vm_auth_scanned_date"):
        return "authenticated"
    return "unauthenticated"


def host_row(host: Mapping[str, Any]) -> dict[str, Any]:
    """A host (one parsed ``HOST`` of the host list) as an asset row; ``{}`` without a host id."""
    host_id = _text(host.get("id"), 64)
    if not host_id:
        return {}
    names = strings([host.get("fqdn"), host.get("dns"), host.get("netbios")])
    ips = strings([host.get("ip"), host.get("ipv6")], 64)
    seen = [_seen(host.get(k)) for k in ("last_activity", "last_vuln_scan_datetime", "last_vm_scanned_date")]
    return scanner_row(
        QUALYS,
        host_id,
        names=names,
        ips=ips,
        macs=[],
        os_name=_text(host.get("os"), 120),
        seen_by=coverage(host),
        groups=[(gid, name) for gid, name in host.get("tags") or [] if gid and name],
        cloud_id=_text(host.get("cloud_resource_id"), 300),
        last_seen=max((s for s in seen if s), default=""),
        first_seen=_seen(host.get("first_found_date")),
    )


_FIELDS = (
    "ID",
    "IP",
    "IPV6",
    "TRACKING_METHOD",
    "DNS",
    "NETBIOS",
    "OS",
    "FIRST_FOUND_DATE",
    "LAST_ACTIVITY",
    "LAST_VULN_SCAN_DATETIME",
    "LAST_VM_SCANNED_DATE",
    "LAST_VM_AUTH_SCANNED_DATE",
    "CLOUD_RESOURCE_ID",
)


def host_page(content: str) -> tuple[list[dict[str, Any]], str, str]:
    """One host list page (pure): the hosts, the ``id_min`` of the next page (``""`` on the last), an error."""
    root = vmdr.parse_xml(content)
    if root is None:
        return [], "", "Qualys: host list page unreadable"
    code = vmdr.text_of(root.find("RESPONSE"), "CODE")
    if code:
        return [], "", f"Qualys: API error {code}"
    hosts: list[dict[str, Any]] = []
    for host in root.findall(".//HOST_LIST/HOST"):
        row: dict[str, Any] = {tag.lower(): vmdr.text_of(host, tag) for tag in _FIELDS}
        row["fqdn"] = vmdr.text_of(host, "DNS_DATA/FQDN")
        row["tags"] = [
            (vmdr.text_of(tag, "TAG_ID") or vmdr.text_of(tag, "NAME"), vmdr.text_of(tag, "NAME"))
            for tag in host.findall("TAGS/TAG")
        ]
        hosts.append(row)
    id_min = vmdr.next_id_min(root)
    if id_min is None:
        return [], "", "Qualys: next host list page unreadable"
    return hosts, id_min, ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


async def list_hosts(token: str, *, client: Any = None) -> tuple[list[dict[str, Any]], str]:
    """Every host of the host list (``base_url||username||password``), or the error; never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token
    from app.integrations.providers.qualys import build_qualys_headers, qualys_api_base
    from app.services.branding import get_cached_branding

    base_url, username, password = (p.strip() for p in parse_compound_token(token, 3, greedy_last=True))
    if not username or not password:
        return [], ACCESS.no_token()
    api = qualys_api_base(base_url)
    headers = build_qualys_headers(username, password, get_cached_branding().name)
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        hosts: list[dict[str, Any]] = []
        async for found in vmdr.each_page(
            http,
            api,
            headers,
            vmdr.HOSTS,
            action="read the host list",
            params={
                "action": "list",
                "details": "All",
                "show_tags": "1",
                "show_cloud_tags": "0",
                "truncation_limit": PAGE,
            },
            read_page=host_page,
            max_pages=MAX_PAGES,
            unread="Qualys: no answer",
            cut=f"Qualys: host list cut at {MAX_PAGES} pages",
            refused=ACCESS.refused,
        ):
            hosts.extend(found)
        return hosts, ""
    except CutReadError as cut:
        return [], cut.args[0]  # the text as it was raised: it may carry its failure kind
    except Exception as exc:  # reported, never guessed
        logger.warning("Qualys host list read failed: %s", format_exception_message(exc))
        return [], failure(f"{LABEL}: {type(exc).__name__}", exc)
    finally:
        if own:
            await http.__aexit__(None, None, None)


async def _listed(token: str, client: Any) -> tuple[list[tuple[dict[str, Any], TagGroups]], str]:
    """The rows of the asset list with each row's tag groups, or the error."""
    hosts, err = await list_hosts(token, client=client)
    return [(host_row(h), [(g, n) for g, n in h.get("tags") or [] if g and n]) for h in hosts], err


async def read_assets(token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """The assets, ``limit`` rows at most; the list carries no installed software."""
    listed, err = await _listed(token, client)
    return listed_assets(listed, err, filters, limit=limit)


async def read_groups(token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    """The tags as asset groups, each holding the assets it tags."""
    listed, err = await _listed(token, client)
    tagged = [(row["external_id"], groups) for row, groups in listed if row]
    return tag_groups_read(QUALYS, GROUP_LABEL, tagged, err, filters, limit=limit)
