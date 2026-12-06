# SPDX-License-Identifier: Apache-2.0

"""Okta as an inventory source (#3929): recorded Okta Management API answers, no live tenant."""

from __future__ import annotations

from typing import Any

import pytest

from app.services import organization_context_import as imp
from app.services import organization_context_okta as okta
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.organization_context import AssetEntry
from app.services.organization_context_sources import DISPLAY_NAMES

TOKEN = "https://acme.okta.com||00token"

ADMINS = [{"id": "00u_admin", "orn": "orn:okta:directory:1:users:00u_admin"}, {"id": "00u_help"}]
ROLES = {
    "00u_admin": [{"type": "SUPER_ADMIN"}, {"type": "READ_ONLY_ADMIN"}],
    "00u_help": [{"type": "HELP_DESK_ADMIN"}],
}
USERS = [
    {
        "id": "00u_admin",
        "status": "ACTIVE",
        "profile": {"login": "Admin@Acme.com", "firstName": "Ada", "lastName": "Admin", "email": "admin@acme.com"},
    },
    {"id": "00u_help", "status": "ACTIVE", "profile": {"login": "help@acme.com", "email": "desk@acme.com"}},
    {"id": "00u_staff", "status": "ACTIVE", "profile": {"login": "staff@acme.com"}},
    {"id": "00u_gone", "status": "SUSPENDED", "profile": {"login": "gone@acme.com"}},
]
GROUPS = [
    {"id": "00g_eng", "type": "OKTA_GROUP", "profile": {"name": "Engineering"}},
    {"id": "00g_ad", "type": "APP_GROUP", "profile": {"name": "AD Domain Admins"}},
]
APPS = [
    {"id": "0oa_sf", "label": "Salesforce", "name": "salesforce", "status": "ACTIVE", "signOnMode": "SAML_2_0"},
    {"id": "0oa_old", "label": "Legacy", "status": "INACTIVE"},
]


def _okta(calls: list[str], *, fail: str = "", split_users: bool = False):
    async def get_page(path: str, action: str, params: dict[str, Any]) -> tuple[Any, str, str | None]:
        calls.append(path)
        if fail and path == fail:
            return None, "", "Error: Okta list users failed (HTTP 403)"
        if path == "/iam/assignees/users":
            return {"value": ADMINS, "_links": {}}, "", None
        if path.startswith("/users/") and path.endswith("/roles"):
            return ROLES[path.split("/")[2]], "", None
        if path == "/users":
            if split_users and not params.get("after"):
                return USERS[:2], "cursor2", None
            return (USERS[2:] if split_users else USERS), "", None
        return {"/groups": GROUPS, "/apps": APPS}[path], "", None

    return get_page


async def _read(filters: dict[str, Any], calls: list[str] | None = None, **kw: Any):
    return await okta.read_assets(TOKEN, filters, limit=100, get_page=_okta([] if calls is None else calls, **kw))


def _by_id(read) -> dict[str, dict[str, Any]]:
    return {r["external_id"]: r for r in read.rows}


def test_registered_with_filters_name_and_class() -> None:
    assert "okta" in imp.SECTION_SOURCES["assets"]
    assert imp.SOURCE_FILTERS[("assets", "okta")] == okta.FILTERS
    assert DISPLAY_NAMES["okta"] == "Okta"
    assert BUILTIN_SOURCE_CLASSES["okta"] == "idp"


def test_criticality_from_admin_roles() -> None:
    assert okta.criticality(["SUPER_ADMIN"]) == "very_high"
    assert okta.criticality(["HELP_DESK_ADMIN"]) == "high"
    assert okta.criticality([]) == "unknown"


@pytest.mark.asyncio
async def test_default_read_keeps_admins_groups_and_active_apps() -> None:
    calls: list[str] = []
    read = await _read({}, calls, split_users=True)
    assert not read.error
    rows = _by_id(read)
    admin = rows["okta:user/00u_admin"]
    assert admin["name"] == "admin@acme.com"
    assert (admin["category"], admin["subcategory"], admin["criticality"]) == ("identity", "user_account", "very_high")
    assert "privileged" in admin["tags"] and "okta_role:SUPER_ADMIN" in admin["tags"]
    help_desk = rows["okta:user/00u_help"]
    assert help_desk["criticality"] == "high" and "mail:desk@acme.com" in help_desk["tags"]
    # A user without an admin role is left out by default.
    assert "okta:user/00u_staff" not in rows
    assert rows["okta:group/00g_ad"]["subcategory"] == "group"
    assert "group_type:app_group" in rows["okta:group/00g_ad"]["tags"]
    salesforce = rows["okta:application/0oa_sf"]
    assert salesforce["subcategory"] == "non_human_identity" and "sign_on:saml_2_0" in salesforce["tags"]
    assert "okta:application/0oa_old" not in rows
    # The users list was followed across its two pages; the roles were read per admin.
    assert calls.count("/users") == 2
    assert "/users/00u_admin/roles" in calls
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_all_users_and_disabled_filters() -> None:
    rows = _by_id(await _read({"include_all_users": "true", "include_disabled": "on"}))
    assert rows["okta:user/00u_staff"]["criticality"] == "unknown"
    assert rows["okta:user/00u_gone"]["status"] == "inactive"
    assert rows["okta:application/0oa_old"]["status"] == "inactive"


@pytest.mark.asyncio
async def test_kind_filter_reads_only_what_is_asked() -> None:
    calls: list[str] = []
    read = await _read({"okta_type": ["group"]}, calls)
    assert {r["external_id"].split("/")[0] for r in read.rows} == {"okta:group"}
    assert calls == ["/groups"]


@pytest.mark.asyncio
async def test_refused_read_fails_whole_with_the_role_needed() -> None:
    read = await _read({}, fail="/users")
    assert read.error and "Read-Only Administrator" in read.error
    assert not read.rows


@pytest.mark.asyncio
async def test_missing_token_is_reported_without_a_call() -> None:
    calls: list[str] = []
    read = await okta.read_assets("https://acme.okta.com||", {}, limit=10, get_page=_okta(calls))
    assert "configure it again" in read.error
    assert calls == []
