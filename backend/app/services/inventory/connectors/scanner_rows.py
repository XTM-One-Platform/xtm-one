# SPDX-License-Identifier: Apache-2.0

"""What the vulnerability scanners share as inventory sources (#3928, slice 2): one row shape, one reading of their tags.

The assets a scanner sees are the ones nobody else may list: a host found on a network scan, a server no
endpoint agent was ever installed on. Each scanner is a reader of its own in this package; here is what a
row of any of them holds:

- the identity keys of ``inventory.asset_identity`` (hostname, FQDN, IP and MAC addresses) and, when the
  scanner saw it in a cloud, the cloud resource id the cloud sources write, so one host seen by a scanner,
  an EDR and a cloud merges into one asset;
- how the scanner sees it, as a tag: ``<source>:agent`` when its own agent reports it,
  ``<source>:authenticated`` when a credentialed scan assessed it, else ``<source>:unauthenticated``
  (network discovery only); ``scanner:no_agent`` marks an asset it reaches with no agent of its own, the
  starting point of the unmanaged asset review;
- the scanner's tags, which are the asset groups too.

A list that failed, timed out or was cut answers an error, so a sync retires nothing on a partial read.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app.services.inventory.connectors.microsoft import (
    EndpointRead,
    _hostname_and_fqdn,
    _text,
    os_family,
    server_from_os,
    taxonomy,
)
from app.services.inventory.connectors.source_access import GroupRead, group_row, matches_search
from app.services.inventory.systems import without_publisher

#: The fixed values of the two filters every scanner has.
COVERAGE_FILTER_VALUES: dict[str, tuple[str, ...]] = {
    "scan_coverage": ("agent", "authenticated", "unauthenticated"),
    "last_seen_days": ("7", "30", "90"),
}
#: Members kept per tag group at most.
MAX_GROUP_MEMBERS = 5000
#: Pages of an asset list read at most: past it the read answers an error.
MAX_PAGES = 200
#: The tag groups of an asset: ``(group id, group name)``.
TagGroups = list[tuple[str, str]]

_IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else ([] if value in (None, "") else [value])


def strings(value: Any, limit: int = 255) -> list[str]:
    return list(dict.fromkeys(_text(v, limit) for v in as_list(value) if _text(v, limit)))


def mac_strings(value: Any) -> list[str]:
    out: list[str] = []
    for item in strings(value, 64):
        text = item.replace("-", ":").lower()
        if len(text) == 12 and ":" not in text:
            text = ":".join(text[i : i + 2] for i in range(0, 12, 2))
        out.append(text)
    return list(dict.fromkeys(out))[:10]


def coverage_tags(source: str, seen_by: str, groups: TagGroups) -> list[str]:
    """The tags of a scanned asset: how *source* sees it, no agent of its own, then the scanner's tags."""
    tags = [f"{source}:{seen_by}"]
    if seen_by != "agent":
        tags.append("scanner:no_agent")
    tags.extend(f"tag:{name}"[:60] for _gid, name in groups)
    return list(dict.fromkeys(tags))[:50]


def scanner_row(
    source: str,
    external_id: str,
    *,
    names: list[str],
    ips: list[str],
    macs: list[str],
    os_name: str,
    seen_by: str,
    groups: TagGroups,
    cloud_id: str,
    last_seen: str,
    first_seen: str = "",
) -> dict[str, Any]:
    """One asset of a scanner's list as an asset row."""
    fqdn_or_host = next((n for n in names if "." in n and not _IPV4.match(n)), "") or next(iter(names), "")
    hostname, fqdn = _hostname_and_fqdn(fqdn_or_host)
    product = without_publisher(os_name)
    category, subcategory = taxonomy(product)
    return {
        "name": (fqdn or hostname or (ips[0] if ips else "") or external_id)[:200],
        "category": category,
        "subcategory": subcategory,
        "server_from_os": server_from_os(subcategory, product, stated=bool(cloud_id)),
        "tags": coverage_tags(source, seen_by, groups),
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
        "first_seen": first_seen,
    }


def wanted_coverage(filters: Mapping[str, Any]) -> set[str]:
    """The ways of seeing an asset ``scan_coverage`` keeps; empty keeps every one."""
    return {str(v).strip().lower() for v in as_list(filters.get("scan_coverage")) if str(v).strip()}


def last_seen_days(filters: Mapping[str, Any]) -> int:
    """``last_seen_days`` as a number, 0 when it is not set or no number."""
    try:
        return max(int(filters.get("last_seen_days") or 0), 0)
    except (TypeError, ValueError):
        return 0


def row_matches(row: Mapping[str, Any], filters: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    """Whether a row passes ``scan_coverage`` and ``last_seen_days`` (read client-side)."""
    wanted = wanted_coverage(filters)
    if wanted and not any(f"{row['source']}:{w}" in row.get("tags", []) for w in wanted):
        return False
    days = last_seen_days(filters)
    if not days:
        return True
    try:
        seen = datetime.fromisoformat(str(row.get("last_seen") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return seen >= (now or datetime.now(UTC)) - timedelta(days=days)


def listed_assets(
    listed: Iterable[tuple[dict[str, Any], TagGroups]], error: str, filters: Mapping[str, Any], *, limit: int
) -> EndpointRead:
    """The rows of an asset list that pass *filters*, ``limit`` at most, or the *error* that stopped it."""
    result = EndpointRead()
    if error:
        result.error = error
        return result
    kept = [row for row, _groups in listed if row and row_matches(row, filters)]
    result.total = len(kept)
    result.truncated = len(kept) > limit
    result.rows = kept[:limit]
    return result


def tag_groups_read(
    source: str,
    label: str,
    tagged: Iterable[tuple[str, TagGroups]],
    error: str,
    filters: Mapping[str, Any],
    *,
    limit: int,
) -> GroupRead:
    """The scanner's tags as asset groups, each holding the asset ids it tags (#1556 model)."""
    result = GroupRead()
    if error:
        result.error = error
        return result
    wanted = dict(filters)
    names: dict[str, str] = {}
    members: dict[str, list[str]] = {}
    for asset_id, groups in tagged:
        for gid, name in groups:
            if not matches_search(name, wanted):
                continue
            names.setdefault(gid, name)
            group = members.setdefault(gid, [])
            if asset_id and len(group) < MAX_GROUP_MEMBERS:
                group.append(asset_id)
    ordered = sorted(names, key=lambda g: names[g].casefold())
    result.total = len(ordered)
    result.truncated = len(ordered) > limit
    for gid in ordered[:limit]:
        row = group_row(source, f"{source}:tag:{gid}", f"{label} tag {names[gid]}", "", [f"{source}:tag"])
        result.rows.append(row)
        result.members[row["external_id"]] = list(dict.fromkeys(members.get(gid, [])))
    return result
