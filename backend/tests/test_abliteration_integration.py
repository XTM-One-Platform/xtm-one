"""The Abliteration integration: its Administration API client, its read tools and its console routes.

Every answer is typed on the way in, every failure is an ``AbliterationError``
whose public message is a fixed sentence (a 403 names the permission from this
module's own table, never Abliteration's wording), no value a caller chose
reaches a URL unchecked, and the tools the shipped dashboard reads never change
anything. The transport is an ``httpx.MockTransport``: nothing leaves the process.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app.api.deps import require_ai_enabled
from app.api.v1 import abliteration as console
from app.api.v1.helpers import integration_account_holder
from app.api.v1.integrations import _is_sensitive_setting_name
from app.integrations.providers import abliteration as client
from app.tools.base import CallableToolExecutor

_ADMIN_KEY = "admin-key-test"
_PROJECT_KEY = "ak_project_test"


def _install(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def _recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def _client(**kwargs):
        return real(transport=httpx.MockTransport(_recording), **kwargs)

    monkeypatch.setattr(client, "egress_client", _client)
    return seen


class _Stream(httpx.AsyncByteStream):
    """A body served in chunks, as a socket serves it (a ``content=`` body is pre-read)."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self):
        for start in range(0, len(self._body), 512):
            yield self._body[start : start + 512]


def _json(status: int, body) -> httpx.Response:
    return httpx.Response(status, headers={"content-type": "application/json"}, stream=_Stream(json.dumps(body).encode()))


def _error(status: int, code: str) -> httpx.Response:
    return _json(status, {"error": {"message": f"upstream says {code}", "type": "x", "code": code}})


# ---------------------------------------------------------------------------
# Transport and errors
# ---------------------------------------------------------------------------


async def test_the_admin_key_is_sent_as_a_bearer_token_to_the_fixed_host(monkeypatch):
    seen = _install(monkeypatch, lambda r: _json(200, {"id": "org_1", "name": "Acme", "created_at": 1767225600}))
    organization = await client.get_organization(_ADMIN_KEY)
    assert organization == {"id": "org_1", "name": "Acme", "created_at": "2026-01-01T00:00:00+00:00"}
    assert str(seen[0].url) == "https://api.abliteration.ai/v1/organization"
    assert seen[0].headers["authorization"] == f"Bearer {_ADMIN_KEY}"


async def test_a_403_names_the_missing_permission_from_its_own_table(monkeypatch):
    _install(monkeypatch, lambda r: _error(403, "insufficient_permissions <script>"))
    with pytest.raises(client.AbliterationError) as caught:
        await client.get_balance(_ADMIN_KEY)
    assert caught.value.kind == "forbidden"
    assert "'billing:read'" in caught.value.public_message
    assert "upstream says" not in caught.value.public_message
    assert "script" not in caught.value.public_message


@pytest.mark.parametrize(
    ("status", "kind"),
    [(401, "auth"), (404, "not_found"), (409, "conflict"), (422, "invalid_request"), (429, "rate_limited"), (503, "unavailable")],
)
async def test_every_refusal_is_a_fixed_kind(monkeypatch, status, kind):
    _install(monkeypatch, lambda r: _error(status, "x"))
    with pytest.raises(client.AbliterationError) as caught:
        await client.list_policies(_ADMIN_KEY)
    assert caught.value.kind == kind
    assert caught.value.public_message == client._PUBLIC_MESSAGES[kind]


async def test_a_refused_project_key_says_so(monkeypatch):
    _install(monkeypatch, lambda r: _error(401, "invalid_api_key"))
    with pytest.raises(client.AbliterationError) as caught:
        await client.get_credits(_PROJECT_KEY)
    assert caught.value.kind == "project_key_required"


async def test_no_spend_limit_is_none_not_an_error(monkeypatch):
    _install(monkeypatch, lambda r: _error(404, "spend_limit_not_found"))
    assert await client.get_spend_limit(_ADMIN_KEY) is None


@pytest.mark.parametrize("bad", ["../organization", "a/b", "x" * 201, "", "proj 1", "p%2F"])
async def test_a_caller_chosen_id_never_reaches_a_url(monkeypatch, bad):
    seen = _install(monkeypatch, lambda r: _json(200, {"data": [], "has_more": False}))
    with pytest.raises(client.AbliterationError) as caught:
        await client.list_project_keys(_ADMIN_KEY, bad)
    assert caught.value.kind == "invalid_request"
    assert seen == []


async def test_a_create_sends_an_idempotency_key_and_returns_the_secret_once(monkeypatch):
    created = {
        "object": "organization.project.api_key", "id": "key_1", "name": "CI", "redacted_value": "ak_...abcd",
        "created_at": 1767225600, "status": "active", "permissions": [], "owner": {"id": "proj_1", "name": "Prod"},
        "value": "ak_secret_value",
    }  # fmt: skip
    seen = _install(monkeypatch, lambda r: _json(201, created))
    key = await client.create_project_key(_ADMIN_KEY, "proj_1", name="CI")
    assert key["value"] == "ak_secret_value" and key["project_name"] == "Prod"
    assert seen[0].headers["idempotency-key"].startswith("xtm-one-")
    assert json.loads(seen[0].content) == {"name": "CI"}


async def test_a_spend_limit_is_sent_as_the_api_s_decimal_string(monkeypatch):
    seen = _install(
        monkeypatch,
        lambda r: _json(200, {"id": "sl_1", "scope": "organization", "amount_usd": "250.5", "created_at": 1, "updated_at": 2,
                              "alert_threshold_basis_points": 8000}),
    )  # fmt: skip
    limit = await client.set_spend_limit(_ADMIN_KEY, Decimal("250.50"), alert_threshold_percent=80)
    assert json.loads(seen[0].content) == {"amount_usd": "250.5", "alert_threshold_basis_points": 8000}
    assert limit["amount_usd"] == 250.5 and limit["alert_threshold_percent"] == 80


async def test_costs_follow_their_pages_and_split_by_project(monkeypatch):
    pages = {
        None: {"data": [{"start_time": 1767225600, "end_time": 1767312000, "results": [
            {"amount": {"value": "1.5"}, "project_id": "proj_1"}, {"amount": {"value": "0.25"}, "project_id": "proj_2"}]}],
            "has_more": True, "next_page": "p2"},
        "p2": {"data": [{"start_time": 1767312000, "end_time": 1767398400, "results": [
            {"amount": {"value": "2"}, "project_id": "proj_1"}]}], "has_more": False},
    }  # fmt: skip
    seen = _install(monkeypatch, lambda r: _json(200, pages[r.url.params.get("page")]))
    days, truncated = await client.get_costs(_ADMIN_KEY, start_time=1767225600, group_by="project")
    assert not truncated and [d["day"] for d in days] == ["2026-01-01", "2026-01-02"]
    assert seen[0].url.params.get_list("group_by") == ["project_id"]
    summary = client.cost_series(["2026-01-01", "2026-01-02"], days, "project", {"proj_1": "Production"})
    assert summary["total_usd"] == 3.75
    assert summary["series"][0] == {"name": "Production", "points": [{"x": "2026-01-01", "y": 1.5}, {"x": "2026-01-02", "y": 2.0}]}


def test_usage_is_summed_per_model_and_per_day():
    usage = [
        {"day": "2026-01-01", "results": [
            {"model": "large-v2", "project_id": None, "input_tokens": 100, "input_cached_tokens": 10, "output_tokens": 50, "num_model_requests": 2},
            {"model": "flash", "project_id": None, "input_tokens": 10, "input_cached_tokens": 0, "output_tokens": 5, "num_model_requests": 1}]},
        {"day": "2026-01-02", "results": [
            {"model": "large-v2", "project_id": None, "input_tokens": 200, "input_cached_tokens": 0, "output_tokens": 100, "num_model_requests": 3}]},
    ]  # fmt: skip
    summary = client.usage_summary(usage)
    assert summary["total_requests"] == 6
    assert summary["items"] == [{"label": "large-v2", "value": 450}, {"label": "flash", "value": 15}]
    series = client.usage_series(["2026-01-01", "2026-01-02", "2026-01-03"], usage, "requests")
    assert series["series"] == [{"name": "Requests", "points": [{"x": "2026-01-01", "y": 3}, {"x": "2026-01-02", "y": 3}, {"x": "2026-01-03", "y": 0}]}]


def test_the_window_ends_today_and_is_bounded():
    start, days = client.window(3, now=datetime(2026, 11, 30, 15, tzinfo=UTC))
    assert days == ["2026-11-28", "2026-11-29", "2026-11-30"]
    assert start == int(datetime(2026, 11, 28, tzinfo=UTC).timestamp())
    assert len(client.window(10_000)[1]) == client.MAX_DAYS


def test_the_project_key_is_redacted_by_its_name():
    assert _is_sensitive_setting_name(client.PROJECT_KEY_FIELD)


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------


def _tools() -> tuple[list, CallableToolExecutor]:
    executor = CallableToolExecutor()
    return client.build_tools(_ADMIN_KEY, executor), executor


def test_every_tool_only_reads():
    from app.services.tool_classification import definition_tool_type

    definitions, _ = _tools()
    assert len(definitions) == 7
    assert all(d.read_only and definition_tool_type(d) == "read" for d in definitions)
    assert client.build_tools("  ", CallableToolExecutor()) == []


async def test_the_account_tool_lists_what_the_key_may_not_read(monkeypatch):
    async def _forbidden(*_a, **_k):
        raise client._forbidden("spend_limits:read", "403")

    async def _balance(_key):
        return {"available_usd": 42.0, "reserved_usd": 1.0, "owed_usd": 0.0, "standing_status": "good"}

    async def _organization(_key):
        return {"id": "org", "name": "Acme", "created_at": None}

    async def _costs(_key, **_k):
        return [{"day": "2026-11-01", "results": [{"amount_usd": 5.0}]}], False

    monkeypatch.setattr(client, "get_spend_limit", _forbidden)
    monkeypatch.setattr(client, "get_balance", _balance)
    monkeypatch.setattr(client, "get_organization", _organization)
    monkeypatch.setattr(client, "get_costs", _costs)
    from app.tools.base import ToolCall

    _, executor = _tools()
    result = await executor.execute_tool(ToolCall(id="1", name="abliteration_get_account", arguments={}))
    answer = json.loads(result.content)
    assert answer["available_usd"] == 42.0 and answer["month_to_date_usd"] == 5.0
    assert answer["spend_limit_usd"] is None and answer["missing_permissions"] == ["spend_limits:read"]


async def test_a_refused_tool_answers_an_error_the_dashboard_shows(monkeypatch):
    async def _refused(*_a, **_k):
        raise client._error("auth", "401")

    monkeypatch.setattr(client, "get_usage", _refused)
    from app.tools.base import ToolCall

    _, executor = _tools()
    result = await executor.execute_tool(ToolCall(id="1", name="abliteration_get_daily_usage", arguments={"days": 7}))
    assert result.is_error and "refused the integration's credentials" in result.content


# ---------------------------------------------------------------------------
# Console routes
# ---------------------------------------------------------------------------


def _dependency_calls(route: APIRoute) -> set:
    calls, stack = set(), list(route.dependant.dependencies)
    while stack:
        dependency = stack.pop()
        calls.add(dependency.call)
        stack.extend(dependency.dependencies)
    return calls


def test_every_console_route_calls_abliteration_only_with_ai_on():
    routes = [r for r in console.router.routes if isinstance(r, APIRoute)]
    assert len(routes) == 16
    for route in routes:
        assert require_ai_enabled in _dependency_calls(route), route.path


@pytest.mark.parametrize(
    ("company_managed", "is_admin", "owner", "holder"),
    [
        (True, True, False, True),
        (True, False, True, False),
        (False, False, True, True),
        (False, False, False, False),
        (False, True, False, False),
    ],
)
def test_the_account_holder_is_the_admin_or_the_owner(company_managed, is_admin, owner, holder):
    """An admin holds a company-managed account, never a colleague's personal one."""
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=is_admin)
    integration = SimpleNamespace(is_company_managed=company_managed, user_id=user.id if owner else uuid.uuid4())
    assert integration_account_holder(user, integration) is holder


async def test_a_config_grantee_cannot_revoke_a_key(monkeypatch):
    integration = SimpleNamespace(id=uuid.uuid4(), provider="abliteration", name="A", is_company_managed=True, user_id=None)

    async def _load(*_a):
        return integration

    monkeypatch.setattr(console, "_load", _load)
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=False)
    with pytest.raises(HTTPException) as caught:
        await console.revoke_project_key(str(integration.id), "proj_1", "key_1", request=None, user=user, db=None)
    assert caught.value.status_code == 403


@pytest.mark.parametrize(("kind", "status"), [("forbidden", 424), ("not_found", 404), ("rate_limited", 429), ("auth", 424)])
def test_a_refusal_is_never_a_401_or_502(kind, status):
    exc = client._forbidden("billing:read", "x") if kind == "forbidden" else client._error(kind, "x")
    answer = console._upstream_failure(exc)
    assert answer.status_code == status
    assert answer.detail["code"] == f"abliteration_{kind}"
