"""Okta integration (#3929, slice 1): read-only identity tools on recorded fixtures.

Every Okta call goes through ``safe_request``, monkeypatched here with a router
that answers recorded Okta API v1 payloads (shapes from the Okta management API
reference), so no network is touched and no tenant is needed.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG, build_dummy_token, build_provider_tools
from app.integrations.providers import okta
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolCall

_TOKEN = "https://acme.okta.com||00a-recorded-token"

USER = {
    "id": "00u1abcd",
    "status": "LOCKED_OUT",
    "created": "2025-01-02T10:00:00.000Z",
    "activated": "2025-01-02T10:05:00.000Z",
    "statusChanged": "2026-12-01T08:00:00.000Z",
    "lastLogin": "2026-11-30T17:42:00.000Z",
    "passwordChanged": "2026-06-01T09:00:00.000Z",
    "profile": {
        "firstName": "Ada",
        "lastName": "Lovelace",
        "login": "ada@acme.example",
        "email": "ada@acme.example",
        "department": "Finance",
        "title": "Controller",
    },
    "credentials": {"provider": {"type": "OKTA", "name": "OKTA"}},
}
GROUP = {"id": "00g1", "type": "OKTA_GROUP", "profile": {"name": "Finance", "description": "Finance team"}}
APP = {"id": "0oa1", "name": "salesforce", "label": "Salesforce", "status": "ACTIVE", "signOnMode": "SAML_2_0"}
EVENT = {
    "uuid": "e-1",
    "published": "2026-12-01T07:59:00.000Z",
    "eventType": "user.risk.change",
    "severity": "WARN",
    "displayMessage": "User risk level changed",
    "actor": {"alternateId": "system@okta.com"},
    "client": {"ipAddress": "203.0.113.7", "geographicalContext": {"city": "Lagos", "country": "Nigeria"}},
    "outcome": {"result": "SUCCESS", "reason": "risk HIGH"},
    "target": [{"alternateId": "ada@acme.example"}],
}


class _Resp:
    def __init__(self, payload: Any, link: str = ""):
        self._payload = payload
        self.headers = {"link": link} if link else {}

    def json(self) -> Any:
        return self._payload


class _Router:
    """A fake ``safe_request``: answers by path, records every call."""

    def __init__(self, routes: dict[str, tuple[Any, str]] | None = None, error: str | None = None):
        self.routes = routes or {}
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, _provider, action, **kwargs):
        self.calls.append({"method": method, "url": url, "action": action, **kwargs})
        if self.error:
            return None, self.error
        path = url.split("/api/v1", 1)[1]
        payload, link = self.routes.get(path, (None, ""))
        return _Resp(payload, link), None


def _build(monkeypatch, router: _Router, token: str = _TOKEN) -> CallableToolExecutor:
    monkeypatch.setattr(okta, "safe_request", router)
    executor = CallableToolExecutor()
    okta.build_tools(token, executor)
    return executor


async def _run(executor: CallableToolExecutor, name: str, **arguments: Any):
    return await executor.execute_tool(ToolCall(id="c", name=name, arguments=arguments))


# --- Registration and catalog -------------------------------------------------


def test_the_provider_is_registered_with_a_url_dummy_and_lists_its_tools():
    assert PROVIDER_TOOLS["okta"] is okta.build_tools
    assert build_dummy_token("okta") == "https://dummy.example.com||__dummy__"
    names = {t.name for t in build_provider_tools()["okta"]}
    assert {"list_okta_users", "list_okta_security_events", "get_okta_threatinsight_config"} <= names


def test_every_tool_is_declared_read_only_and_none_writes():
    defs = okta.build_tools(build_dummy_token("okta"), CallableToolExecutor())
    assert len(defs) == 13
    assert all(d.read_only and not d.writes for d in defs)
    assert all(d.source == "integration:okta" for d in defs)
    assert {t.tool_type for t in build_provider_tools()["okta"]} == {"read"}


def test_the_catalog_entry_asks_for_the_org_url_and_the_token():
    entry = PROVIDER_CATALOG["okta"]
    assert entry["integration_category"] == "identity_access"
    assert entry["fields"] == ["api_key"]
    assert set(entry["extra_fields"]) == {"base_url"}
    assert entry["extra_field_required_when"] == {"base_url": {}}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("acme.okta.com", "https://acme.okta.com"),
        ("https://acme.okta.com/", "https://acme.okta.com"),
        ("https://acme.okta.com/api/v1", "https://acme.okta.com"),
        ("  https://acme.oktapreview.com  ", "https://acme.oktapreview.com"),
        ("", ""),
    ],
)
def test_the_org_url_is_reduced_to_its_origin(raw, expected):
    assert okta.okta_org_url(raw) == expected


def test_the_headers_carry_the_ssws_token():
    assert okta.build_okta_headers("t0k")["Authorization"] == "SSWS t0k"


@pytest.mark.parametrize(
    ("link", "cursor"),
    [
        (
            '<https://acme.okta.com/api/v1/users?limit=2>; rel="self", '
            '<https://acme.okta.com/api/v1/users?after=00u2&limit=2>; rel="next"',
            "00u2",
        ),
        ('<https://acme.okta.com/api/v1/users?limit=2>; rel="self"', ""),
        ("", ""),
    ],
)
def test_the_next_cursor_is_read_from_the_link_header(link, cursor):
    assert okta.next_cursor(link) == cursor


# --- Users ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_users_combines_search_and_status_and_names_the_next_page(monkeypatch):
    router = _Router({"/users": ([USER], '<https://acme.okta.com/api/v1/users?after=00u9>; rel="next"')})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_okta_users", search='profile.department eq "Finance"', status="locked_out")
    assert not result.is_error
    assert "Ada Lovelace (ada@acme.example)" in result.content
    assert "LOCKED_OUT" in result.content
    assert "after=00u9" in result.content
    params = router.calls[0]["params"]
    assert params["search"] == '(profile.department eq "Finance") and (status eq "LOCKED_OUT")'
    assert "q" not in params
    assert router.calls[0]["headers"]["Authorization"] == "SSWS 00a-recorded-token"
    assert router.calls[0]["retry_statuses"]


@pytest.mark.asyncio
async def test_list_users_free_text_uses_q_and_caps_the_page(monkeypatch):
    router = _Router({"/users": ([], "")})
    executor = _build(monkeypatch, router)
    await _run(executor, "list_okta_users", query="ada", count=999)
    assert router.calls[0]["params"] == {"limit": 200, "q": "ada"}


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"status": "ACTIVE"}, {"search": 'profile.department eq "Finance"'}])
async def test_list_users_refuses_query_with_search_or_status(monkeypatch, extra):
    router = _Router({"/users": ([USER], "")})
    result = await _run(_build(monkeypatch, router), "list_okta_users", query="ada", **extra)
    assert result.content.startswith("Error: query cannot be combined with search or status")
    assert router.calls == []


@pytest.mark.asyncio
async def test_get_user_reads_the_profile_and_dates(monkeypatch):
    router = _Router({"/users/ada@acme.example": (USER, "")})
    result = await _run(_build(monkeypatch, router), "get_okta_user", user_id="ada@acme.example")
    assert "department: Finance" in result.content
    assert "created: 2025-01-02 10:00:00" in result.content
    assert "credentials provider: OKTA" in result.content


@pytest.mark.asyncio
async def test_a_user_without_factors_reads_no_mfa(monkeypatch):
    router = _Router({"/users/00u1abcd/factors": ([], "")})
    result = await _run(_build(monkeypatch, router), "list_okta_user_factors", user_id="00u1abcd")
    assert result.content == "User 00u1abcd has no MFA factor enrolled."


@pytest.mark.asyncio
async def test_factors_and_roles_are_listed(monkeypatch):
    router = _Router(
        {
            "/users/00u1/factors": ([{"id": "f1", "factorType": "push", "provider": "OKTA", "status": "ACTIVE"}], ""),
            "/users/00u1/roles": (
                [
                    {
                        "id": "r1",
                        "type": "SUPER_ADMIN",
                        "label": "Super Administrator",
                        "assignmentType": "USER",
                        "status": "ACTIVE",
                    }
                ],
                "",
            ),
            "/users/00u1/groups": ([GROUP], ""),
        }
    )
    executor = _build(monkeypatch, router)
    assert "push (OKTA)" in (await _run(executor, "list_okta_user_factors", user_id="00u1")).content
    assert "Super Administrator [SUPER_ADMIN]" in (await _run(executor, "list_okta_user_roles", user_id="00u1")).content
    assert "Finance [OKTA_GROUP]" in (await _run(executor, "list_okta_user_groups", user_id="00u1")).content


@pytest.mark.asyncio
async def test_a_missing_id_is_refused_before_any_call(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_okta_user", user_id=" ")
    assert result.content.startswith("Error: ")
    assert router.calls == []


# --- Groups, applications, admins ----------------------------------------------


@pytest.mark.asyncio
async def test_groups_members_apps_and_assigned_users(monkeypatch):
    router = _Router(
        {
            "/groups": ([GROUP], ""),
            "/groups/00g1/users": ([USER], ""),
            "/apps": ([APP], ""),
            "/apps/0oa1/users": (
                [
                    {
                        "id": "00u1abcd",
                        "scope": "GROUP",
                        "status": "PROVISIONED",
                        "credentials": {"userName": "ada@acme.example"},
                    }
                ],
                "",
            ),
        }
    )
    executor = _build(monkeypatch, router)
    assert "Finance" in (await _run(executor, "list_okta_groups", query="Fin")).content
    assert "Ada Lovelace" in (await _run(executor, "list_okta_group_members", group_id="00g1")).content
    apps = await _run(executor, "list_okta_apps", status="active")
    assert "Salesforce (salesforce)" in apps.content
    assert router.calls[2]["params"]["filter"] == 'status eq "ACTIVE"'
    assigned = await _run(executor, "list_okta_app_users", app_id="0oa1")
    assert "ada@acme.example" in assigned.content and "scope: GROUP" in assigned.content


@pytest.mark.asyncio
async def test_admins_read_the_iam_assignees_and_their_next_link(monkeypatch):
    payload = {
        "value": [{"id": "00u1abcd", "orn": "orn:okta:directory:00o1:users:00u1abcd"}],
        "_links": {"next": {"href": "https://acme.okta.com/api/v1/iam/assignees/users?after=00u5"}},
    }
    router = _Router({"/iam/assignees/users": (payload, "")})
    result = await _run(_build(monkeypatch, router), "list_okta_admins")
    assert "00u1abcd" in result.content
    assert "after=00u5" in result.content


# --- System Log and security events ---------------------------------------------


@pytest.mark.asyncio
async def test_the_system_log_passes_window_filter_and_query(monkeypatch):
    router = _Router({"/logs": ([EVENT], "")})
    result = await _run(
        _build(monkeypatch, router),
        "list_okta_system_log",
        since="2026-12-01T00:00:00Z",
        filter='outcome.result eq "FAILURE"',
        query="ada",
    )
    params = router.calls[0]["params"]
    assert params["since"] == "2026-12-01T00:00:00Z"
    assert params["filter"] == 'outcome.result eq "FAILURE"'
    assert params["q"] == "ada"
    assert params["sortOrder"] == "DESCENDING"
    assert "until" not in params
    assert "user.risk.change" in result.content
    assert "ip: 203.0.113.7" in result.content and "Lagos, Nigeria" in result.content


@pytest.mark.asyncio
async def test_security_events_filter_on_the_security_types_by_default(monkeypatch):
    router = _Router({"/logs": ([EVENT], "")})
    await _run(_build(monkeypatch, router), "list_okta_security_events")
    expression = router.calls[0]["params"]["filter"]
    for event_type in okta.SECURITY_EVENT_TYPES:
        assert f'eventType eq "{event_type}"' in expression
    assert expression.count(" or ") == len(okta.SECURITY_EVENT_TYPES) - 1


@pytest.mark.asyncio
async def test_security_events_take_an_explicit_type_list(monkeypatch):
    router = _Router({"/logs": ([], "")})
    await _run(_build(monkeypatch, router), "list_okta_security_events", event_types="security.threat.detected")
    assert router.calls[0]["params"]["filter"] == 'eventType eq "security.threat.detected"'


@pytest.mark.asyncio
async def test_the_threatinsight_configuration_is_explained(monkeypatch):
    router = _Router({"/threats/configuration": ({"action": "audit", "excludeZones": ["nzo1"]}, "")})
    result = await _run(_build(monkeypatch, router), "get_okta_threatinsight_config")
    assert "log only" in result.content
    assert "nzo1" in result.content


# --- Errors and missing configuration --------------------------------------------


@pytest.mark.asyncio
async def test_a_provider_error_is_returned_as_is(monkeypatch):
    router = _Router(error="Error: Okta list users failed (HTTP 401): Invalid token provided")
    result = await _run(_build(monkeypatch, router), "list_okta_users")
    assert result.content.startswith("Error: Okta list users failed (HTTP 401)")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "needle"),
    [("||00a-token", "org URL is not configured"), ("https://acme.okta.com||", "API token is not configured")],
)
async def test_a_missing_org_url_or_token_is_said_without_a_call(monkeypatch, token, needle):
    router = _Router()
    result = await _run(_build(monkeypatch, router, token), "list_okta_groups")
    assert needle in result.content and result.content.startswith("Error: ")
    assert router.calls == []


@pytest.mark.asyncio
async def test_validate_connection_reads_the_token_user(monkeypatch):
    router = _Router({"/users/me": ({"profile": {"login": "svc-xtm@acme.example"}}, "")})
    monkeypatch.setattr(okta, "safe_request", router)
    ok, message = await okta.validate_connection("acme.okta.com", "t0k")
    assert ok and message == "Connected to https://acme.okta.com as svc-xtm@acme.example"
    assert router.calls[0]["url"] == "https://acme.okta.com/api/v1/users/me"
    assert (await okta.validate_connection("", "t0k"))[0] is False
    assert (await okta.validate_connection("acme.okta.com", " "))[0] is False
