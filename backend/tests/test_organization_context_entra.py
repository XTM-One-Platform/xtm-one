# SPDX-License-Identifier: Apache-2.0

"""Entra ID as an inventory source (#3928 S4): recorded Microsoft Graph answers, no live tenant."""

from __future__ import annotations

from typing import Any, cast

import pytest

from app.services.inventory import platform_import as imp
from app.services.inventory.asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.inventory.connectors import entra
from app.services.inventory.sources import DISPLAY_NAMES
from app.services.organization.profile import AssetEntry

ADMIN = "11111111-aaaa-4bbb-8ccc-000000000001"
ANALYST = "11111111-aaaa-4bbb-8ccc-000000000002"
GUEST = "11111111-aaaa-4bbb-8ccc-000000000003"
DISABLED_ADMIN = "11111111-aaaa-4bbb-8ccc-000000000004"
SP_APP = "22222222-aaaa-4bbb-8ccc-000000000001"
SP_MI = "22222222-aaaa-4bbb-8ccc-000000000002"
APP = "33333333-aaaa-4bbb-8ccc-000000000001"
GROUP_ROLE = "44444444-aaaa-4bbb-8ccc-000000000001"
GROUP_PLAIN = "44444444-aaaa-4bbb-8ccc-000000000002"

ROLES = [
    {"id": "r1", "displayName": "Global Administrator", "members": [{"id": ADMIN}, {"id": DISABLED_ADMIN}]},
    {"id": "r2", "displayName": "Reports Reader", "members": [{"id": GUEST}, {"id": SP_APP}]},
    {"id": "r3", "displayName": "Helpdesk Administrator", "members": [{"id": GROUP_ROLE}]},
]
USERS = [
    {
        "id": ADMIN,
        "userPrincipalName": "Admin@Contoso.com",
        "displayName": "Admin",
        "accountEnabled": True,
        "userType": "Member",
    },
    {"id": ANALYST, "userPrincipalName": "analyst@contoso.com", "displayName": "Analyst", "accountEnabled": True},
    {
        "id": GUEST,
        "userPrincipalName": "ext_partner.com#EXT#@contoso.onmicrosoft.com",
        "mail": "ext@partner.com",
        "accountEnabled": True,
        "userType": "Guest",
    },
    {"id": DISABLED_ADMIN, "userPrincipalName": "old-admin@contoso.com", "accountEnabled": False},
]
SPS = [
    {"id": SP_APP, "appId": "AAAA-1", "displayName": "Backup service", "servicePrincipalType": "Application"},
    {"id": SP_MI, "appId": "BBBB-2", "displayName": "vm-web-identity", "servicePrincipalType": "ManagedIdentity"},
]
APPS = [{"id": APP, "appId": "CCCC-3", "displayName": "Line of business app", "signInAudience": "AzureADMyOrg"}]
GROUPS = [
    {
        "id": GROUP_ROLE,
        "displayName": "Tier 1 helpdesk",
        "securityEnabled": True,
        "groupTypes": [],
        "isAssignableToRole": True,
    },
    {"id": GROUP_PLAIN, "displayName": "All staff", "securityEnabled": False, "groupTypes": ["Unified"]},
]
ANSWERS: dict[str, list[dict[str, Any]]] = {
    "/directoryRoles": ROLES,
    "/users": USERS,
    "/servicePrincipals": SPS,
    "/applications": APPS,
    "/groups": GROUPS,
}


def _graph(calls: list[str], *, fail: str = "", split_users: bool = False):
    async def get_json(path: str, action: str, **kwargs: Any) -> tuple[dict[str, Any] | None, str | None]:
        calls.append(path)
        if fail and path == fail:
            return None, "HTTP 403 Authorization_RequestDenied"
        if path.startswith("https://graph.microsoft.com/v1.0/users?page=2"):
            return {"value": USERS[2:]}, None
        if split_users and path == "/users":
            return {"value": USERS[:2], "@odata.nextLink": "https://graph.microsoft.com/v1.0/users?page=2"}, None
        return {"value": ANSWERS[path]}, None

    return get_json


async def _read(filters: dict[str, Any], calls: list[str] | None = None, **kw: Any):
    return await entra.read_assets(
        "tenant||client||secret", filters, limit=100, get_json=_graph([] if calls is None else calls, **kw)
    )


def _by_id(read) -> dict[str, dict[str, Any]]:
    return {r["external_id"]: r for r in read.rows}


def test_registered_with_filters_name_and_class() -> None:
    assert "entra" in imp.SECTION_SOURCES["assets"]
    assert imp.SOURCE_FILTERS[("assets", "entra")] == entra.FILTERS
    assert DISPLAY_NAMES["entra"] == "Microsoft Entra ID"
    assert BUILTIN_SOURCE_CLASSES["entra"] == "idp"


def test_criticality_from_directory_roles() -> None:
    assert entra.criticality(["Global Administrator"]) == "very_high"
    assert entra.criticality(["Reports Reader"]) == "high"
    assert entra.criticality([]) == "unknown"


@pytest.mark.asyncio
async def test_default_read_keeps_privileged_users_and_every_other_kind() -> None:
    calls: list[str] = []
    read = await _read({}, calls, split_users=True)
    assert not read.error
    rows = _by_id(read)
    admin = rows[f"entra:user/{ADMIN}"]
    assert admin["name"] == "admin@contoso.com"
    assert (admin["category"], admin["subcategory"]) == ("identity", "user_account")
    assert admin["criticality"] == "very_high"
    assert {"privileged", "entra_role:Global Administrator", "upn:admin@contoso.com"} <= set(admin["tags"])
    guest = rows[f"entra:user/{GUEST}"]
    assert guest["criticality"] == "high" and "guest" in guest["tags"]
    # A user with no directory role is not privileged: left out by default; a disabled one too.
    assert f"entra:user/{ANALYST}" not in rows
    assert f"entra:user/{DISABLED_ADMIN}" not in rows
    sp = rows[f"entra:service_principal/{SP_APP}"]
    assert sp["subcategory"] == "service_account" and sp["criticality"] == "high"
    assert "app_id:aaaa-1" in sp["tags"]
    assert rows[f"entra:service_principal/{SP_MI}"]["subcategory"] == "non_human_identity"
    assert rows[f"entra:application/{APP}"]["subcategory"] == "non_human_identity"
    role_group = rows[f"entra:group/{GROUP_ROLE}"]
    assert role_group["criticality"] == "high" and "role_assignable" in role_group["tags"]
    plain = rows[f"entra:group/{GROUP_PLAIN}"]
    assert plain["criticality"] == "unknown" and "microsoft_365_group" in plain["tags"]
    # The second users page is followed on Graph; every call is a read of Graph.
    assert "https://graph.microsoft.com/v1.0/users?page=2" in calls
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_filters_all_users_disabled_and_kinds() -> None:
    calls: list[str] = []
    read = await _read({"entra_type": ["user"], "include_all_users": "true", "include_disabled": "true"}, calls)
    rows = _by_id(read)
    assert set(rows) == {f"entra:user/{u}" for u in (ADMIN, ANALYST, GUEST, DISABLED_ADMIN)}
    assert rows[f"entra:user/{DISABLED_ADMIN}"]["status"] == "inactive"
    assert rows[f"entra:user/{ANALYST}"]["criticality"] == "unknown"
    # Only the kinds asked are read (the roles always, for the criticality).
    assert calls == ["/directoryRoles", "/users"]


@pytest.mark.asyncio
async def test_refusal_fails_the_read_whole() -> None:
    read = await _read({}, fail="/servicePrincipals")
    assert read.rows == []
    assert "Application.Read.All" in read.error


@pytest.mark.asyncio
async def test_next_page_off_graph_is_refused() -> None:
    async def get_json(path: str, action: str, **kwargs: Any):
        return {"value": [], "@odata.nextLink": "https://evil.example.com/next"}, None

    read = await entra.read_assets("t||c||s", {}, limit=10, get_json=get_json)
    assert "outside Microsoft Graph" in read.error


@pytest.mark.asyncio
async def test_no_token() -> None:
    read = await entra.read_assets("", {}, limit=10)
    assert read.error == entra.no_token_message()


@pytest.mark.asyncio
async def test_options_offer_the_identity_kinds() -> None:
    options = await entra.READER.options(cast(Any, None), "u", entra.ENTRA, "assets")
    assert [o["value"] for o in options.options["entra_type"]] == list(entra.KINDS)
