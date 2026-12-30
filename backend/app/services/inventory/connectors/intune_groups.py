# SPDX-License-Identifier: Apache-2.0

"""The Entra ID device groups of Microsoft Intune as asset groups (#1556).

The groups Intune assigns its policies and apps to. Device categories were not taken: one category per
device, set by hand at enrolment, is a coarser grouping than the groups the tenant already targets. A
group's ``device`` members name their Entra ``deviceId``, mapped to the Intune managed device id through
``azureADDeviceId``; a group with no device member (a user group) is left out. A member no managed device names
(Intune answers its own id for some devices, #7442, or never enrolled it) is answered by its Entra id: the inventory
binds it to the Intune record of the asset that holds that id, else counts it as not resolved. The devices themselves
are read by ``connectors.microsoft``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from app.services.inventory.asset_identity import normalize_identifier, repeats_own_id
from app.services.inventory.connectors import microsoft
from app.services.inventory.connectors.source_access import (
    MAX_MEMBERS_PER_GROUP,
    GroupRead,
    ReadClient,
    SourceAccess,
    group_answer,
    group_row,
    matches_search,
)

INTUNE = microsoft.INTUNE
LABEL = "Microsoft Intune"
ACCESS = SourceAccess(
    INTUNE,
    LABEL,
    group_scope="GroupMember.Read.All, Device.Read.All and DeviceManagementManagedDevices.Read.All",
)
_PAGE = 999
#: Entra groups read at most to apply a name filter (Graph cannot match a substring).
_GROUPS_SCANNED = 50000


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The Graph token of the administrator's Intune integration, or the reason."""
    return await microsoft.access_token(db, user_id, INTUNE)


def device_group_row(group: dict[str, Any]) -> dict[str, Any]:
    tags = ["entra:dynamic"] if "DynamicMembership" in (group.get("groupTypes") or []) else []
    return group_row(INTUNE, group.get("id"), group.get("displayName"), group.get("description"), tags)


def managed_members(devices: list[dict[str, Any]], managed: dict[str, str]) -> list[str]:
    """The Intune managed device ids of a group's Entra device members (by ``deviceId``), else their Entra id (#7442)."""
    out: list[str] = []
    for device in devices:
        if entra := normalize_identifier("device_id", device.get("deviceId")):
            out.append(managed.get(entra, entra))
    return list(dict.fromkeys(out))


async def _paged(client: Any, url: str, headers: dict[str, str], limit: int) -> tuple[list[dict[str, Any]], bool, str]:
    items: list[dict[str, Any]] = []
    next_url: str | None = url
    while next_url:
        data, err = await group_answer(client, "GET", next_url, ACCESS, headers=headers)
        if err or not isinstance(data, dict):
            return items, False, err or f"{INTUNE}: no answer"
        items.extend(v for v in data.get("value") or [] if isinstance(v, dict))
        if len(items) >= limit:
            return items[:limit], bool(data.get("@odata.nextLink")) or len(items) > limit, ""
        next_url = data.get("@odata.nextLink")
    return items, False, ""


async def read_groups(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    result = GroupRead()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "ConsistencyLevel": "eventual"}
    # Graph $filter has no contains() on displayName (startswith only): the name filter is
    # applied to the groups read, a substring match like the other sources (matches_search).
    odata = "securityEnabled eq true"
    searching = bool(str(filters.get("search") or "").strip())
    async with ReadClient(client) as http:
        managed_rows, _cut, err = await _paged(
            http,
            f"{microsoft.GRAPH_BASE}/deviceManagement/managedDevices?$select=id,azureADDeviceId&$top={_PAGE}",
            headers,
            10 * MAX_MEMBERS_PER_GROUP,
        )
        if err:
            result.error = err
            return result
        managed = {
            str(d.get("azureADDeviceId") or "").lower(): str(d.get("id") or "")
            for d in managed_rows
            if d.get("azureADDeviceId") and d.get("id") and not repeats_own_id(INTUNE, d["id"], d["azureADDeviceId"])
        }
        groups, cut, err = await _paged(
            http,
            f"{microsoft.GRAPH_BASE}/groups?$select=id,displayName,description,groupTypes&$top={_PAGE}"
            f"&$filter={quote(odata)}",
            headers,
            _GROUPS_SCANNED if searching else limit,
        )
        if err:
            result.error = err
            return result
        if searching:
            groups = [g for g in groups if matches_search(str(g.get("displayName") or ""), filters)]
            cut = cut or len(groups) > limit
            groups = groups[:limit]
        result.truncated = cut
        for group in groups:
            row = device_group_row(group)
            if not row:
                continue
            devices, member_cut, err = await _paged(
                http,
                f"{microsoft.GRAPH_BASE}/groups/{row['external_id']}/members/microsoft.graph.device?$select=deviceId&$top={_PAGE}",
                headers,
                MAX_MEMBERS_PER_GROUP,
            )
            if err or member_cut:
                result.rows.append(row)
                result.members_unread.add(row["external_id"])
                continue
            if not devices:  # a user group: not a group of assets
                continue
            result.rows.append(row)
            result.members[row["external_id"]] = managed_members(devices, managed)
    result.total = len(result.rows)
    return result
