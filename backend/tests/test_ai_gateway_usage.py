"""The AI Gateway usage integration: whose usage each reader may open, and what reaches the gateway."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app.api.deps import get_current_user, require_ai_enabled
from app.api.v1 import ai_gateway_usage as pages
from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.core.security import encrypt_value
from app.integrations.connectivity import has_connectivity_probe
from app.integrations.providers import ai_gateway_usage as client
from app.services import relays

_BASE = "https://gateway.example.com"
_SLICE = {
    "requests": 3,
    "errors": 1,
    "input_tokens": 10,
    "output_tokens": 5,
    "cached_input_tokens": 0,
    "cache_write_input_tokens": 0,
    "cost_usd": None,
}
_SUMMARY = {
    "totals": _SLICE,
    "by_day": [{"day": "2026-12-01", **_SLICE}],
    "by_model": [{"provider": "openai", "model": "gpt-a", **_SLICE}],
}


def _user(*, admin: bool = False) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), email="someone@example.com", is_admin=admin)


def _integration(*, token: str | None = None, **fields) -> SimpleNamespace:
    extra = {"base_url": _BASE, **({"api_token": token} if token else {})}
    values = {
        "id": uuid.uuid4(),
        "provider": client.PROVIDER,
        "name": "Gateway",
        "user_id": None,
        "is_company_managed": True,
        "relay_group_id": None,
        "extra_config_enc": encrypt_value(json.dumps(extra)),
    }
    return SimpleNamespace(**{**values, **fields})


@pytest.fixture
def seen(monkeypatch) -> list[httpx.Request]:
    """Every request sent to the gateway, which answers the summary and the listing."""
    requests: list[httpx.Request] = []

    def _answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = (
            {"data": [{"id": "gpt-a", "owned_by": "openai", "type": "chat"}]}
            if request.url.path == "/v1/models"
            else _SUMMARY
        )
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(body).encode()))

    monkeypatch.setattr(client, "probe_transport", lambda: httpx.MockTransport(_answer))

    async def _direct(db, integration):
        return None

    monkeypatch.setattr(relays, "integration_egress_route", _direct)
    return requests


def _serve(monkeypatch, integration, *, manages: bool = False) -> None:
    async def _groups(*args):
        return []

    async def _get(*args, **kwargs):
        return integration

    monkeypatch.setattr(pages, "get_user_group_ids", _groups)
    monkeypatch.setattr(pages, "get_user_integration", _get)
    monkeypatch.setattr(pages, "can_manage", lambda *args: manages)


def _claims(request: httpx.Request) -> dict:
    bearer = request.headers["authorization"].removeprefix("Bearer ")
    return jwt.decode(bearer, options={"verify_signature": False})


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


def _dependency_calls(route: APIRoute) -> set:
    calls, stack = set(), list(route.dependant.dependencies)
    while stack:
        dependency = stack.pop()
        calls.add(dependency.call)
        stack.extend(dependency.dependencies)
    return calls


def test_every_route_needs_a_signed_in_user_with_ai_on():
    routes = [route for route in pages.router.routes if isinstance(route, APIRoute)]
    assert {route.path for route in routes} == {
        "/{integration_id}/ai-gateway-usage/overview",
        "/{integration_id}/ai-gateway-usage/usage",
        "/{integration_id}/ai-gateway-usage/models",
    }
    for route in routes:
        calls = _dependency_calls(route)
        assert get_current_user in calls, route.path
        assert require_ai_enabled in calls, route.path


def test_the_integration_is_in_the_catalog_with_a_connectivity_probe():
    entry = PROVIDER_CATALOG[client.PROVIDER]
    assert set(entry["extra_fields"]) == {client.BASE_URL_FIELD, client.TOKEN_FIELD}
    assert has_connectivity_probe(client.PROVIDER)


async def test_another_providers_integration_is_unknown_here(monkeypatch):
    _serve(monkeypatch, _integration(provider="openrouter"))
    with pytest.raises(HTTPException) as raised:
        await pages._gateway(None, _user(), "x")
    assert raised.value.status_code == 404


@pytest.mark.parametrize("base_url", ["", "http://gateway.example.com", "https://u:p@gateway.example.com"])
async def test_a_url_without_https_or_with_credentials_is_refused(monkeypatch, base_url):
    _serve(monkeypatch, _integration(extra_config_enc=encrypt_value(json.dumps({"base_url": base_url}))))
    with pytest.raises(HTTPException) as raised:
        await pages._gateway(None, _user(), "x")
    assert raised.value.detail["code"] == "ai_gateway_usage_url_missing"


# ---------------------------------------------------------------------------
# With the platform's identity
# ---------------------------------------------------------------------------


async def test_own_usage_is_read_with_the_readers_jwt_and_names_nobody(monkeypatch, seen):
    reader = _user()
    _serve(monkeypatch, _integration())

    response = await pages.get_usage("x", scope="me", days=7, user=reader, db=None)

    assert response.scope == "me" and response.totals.requests == 3
    (request,) = seen
    assert request.url.path == "/v1/me/usage/summary"
    # The window alone: the gateway takes whose calls they are from the JWT.
    assert set(parse_qs(urlsplit(str(request.url)).query)) == {"from"}
    claims = _claims(request)
    assert claims["sub"] == str(reader.id)
    assert claims["aud"] == _BASE
    assert "scope" not in claims


async def test_an_admin_reads_the_platform_with_the_scoped_jwt(monkeypatch, seen):
    admin = _user(admin=True)
    _serve(monkeypatch, _integration())

    response = await pages.get_usage("x", scope="platform", days=30, user=admin, db=None)

    assert response.scope == "platform"
    (request,) = seen
    assert request.url.path == "/v1/issuer/usage/summary"
    assert _claims(request)["scope"] == client.ISSUER_USAGE_SCOPE


@pytest.mark.parametrize(
    ("admin", "fields"),
    [
        (False, {}),
        # Someone else's integration names a URL they chose: no platform-wide JWT goes there.
        (True, {"is_company_managed": False, "user_id": uuid.uuid4()}),
    ],
)
async def test_the_platform_usage_is_refused_to_others(monkeypatch, seen, admin, fields):
    _serve(monkeypatch, _integration(**fields), manages=True)

    with pytest.raises(HTTPException) as raised:
        await pages.get_usage("x", scope="platform", days=30, user=_user(admin=admin), db=None)

    assert raised.value.status_code == 403
    assert seen == []


async def test_an_admin_reads_the_platform_from_their_own_integration(monkeypatch, seen):
    admin = _user(admin=True)
    _serve(monkeypatch, _integration(is_company_managed=False, user_id=admin.id))

    overview = await pages.get_overview("x", user=admin, db=None)

    assert overview.can_read_platform and overview.per_person
    assert overview.auth == "platform_identity"


# ---------------------------------------------------------------------------
# With an API token
# ---------------------------------------------------------------------------


async def test_with_a_token_only_its_managers_read_its_usage_and_nobody_per_person(monkeypatch, seen):
    _serve(monkeypatch, _integration(token="gwt_secret"), manages=True)
    manager = _user()

    with pytest.raises(HTTPException) as raised:
        await pages.get_usage("x", scope="me", days=30, user=manager, db=None)
    assert raised.value.detail["code"] == "ai_gateway_usage_no_per_person"

    await pages.get_usage("x", scope="platform", days=30, user=manager, db=None)
    (request,) = seen
    assert request.url.path == "/v1/issuer/usage/summary"
    assert request.headers["authorization"] == "Bearer gwt_secret"

    _serve(monkeypatch, _integration(token="gwt_secret"), manages=False)
    with pytest.raises(HTTPException) as raised:
        await pages.get_usage("x", scope="platform", days=30, user=_user(admin=True), db=None)
    assert raised.value.status_code == 403


async def test_the_models_are_listed_with_the_token_when_one_is_set(monkeypatch, seen):
    _serve(monkeypatch, _integration(token="gwt_secret"))

    response = await pages.list_models("x", user=_user(), db=None)

    assert [m.id for m in response.models] == ["gpt-a"]
    assert seen[0].headers["authorization"] == "Bearer gwt_secret"


# ---------------------------------------------------------------------------
# The gateway's refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (401, {"error": {"code": "invalid_token"}}, "refused"),
        (403, {"error": {"code": "policy_denied"}}, "scope_refused"),
        (404, {"error": {"code": "not_found"}}, "unsupported"),
        (429, {"error": {"code": "rate_limited"}}, "rate_limited"),
        (200, {"totals": "nope"}, "invalid_response"),
    ],
)
async def test_a_refusal_is_a_fixed_sentence(monkeypatch, status, body, kind):
    def _answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, stream=httpx.ByteStream(json.dumps(body).encode()))

    monkeypatch.setattr(client, "probe_transport", lambda: httpx.MockTransport(_answer))

    with pytest.raises(client.AIGatewayUsageError) as raised:
        await client.get_usage_summary(_BASE, "t", platform_wide=True, since=0)

    assert raised.value.kind == kind
    assert "error" not in raised.value.public_message


_SHARED_KEY = "another trusted issuer publishes the key this token is signed with; usage reads need signing keys of the issuer's own"


@pytest.mark.parametrize(
    ("platform_wide", "upstream", "kind"),
    [
        (False, "usage reads are not enabled for this issuer", "usage_reads_off"),
        (True, "usage reads are not enabled for this issuer", "usage_reads_off"),
        (True, "reading the issuer's whole usage needs the scope", "scope_refused"),
        (False, _SHARED_KEY, "signing_key_shared"),
        (True, _SHARED_KEY, "signing_key_shared"),
        # Read in the gateway's full message, not in the 200 bytes the log keeps.
        (True, "x" * 400 + " usage reads are not enabled for this issuer", "usage_reads_off"),
    ],
)
async def test_the_gateway_operators_opt_in_is_named_when_missing(monkeypatch, platform_wide, upstream, kind):
    body = {"error": {"request_id": "r" * 300, "code": "policy_denied", "message": upstream}}

    def _answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, stream=httpx.ByteStream(json.dumps(body).encode()))

    monkeypatch.setattr(client, "probe_transport", lambda: httpx.MockTransport(_answer))

    with pytest.raises(client.AIGatewayUsageError) as raised:
        await client.get_usage_summary(_BASE, "t", platform_wide=platform_wide, since=0)

    assert raised.value.kind == kind


# ---------------------------------------------------------------------------
# The issuer-wide scope is signed in one place only
# ---------------------------------------------------------------------------


def test_only_the_platform_wide_read_signs_the_issuer_scope():
    """No other ``issue_xtm_jwt`` call passes a ``scope``: a JWT carrying the gateway's issuer-wide
    scope is minted for the admin's platform-wide usage read alone, so another feature's JWT,
    sent to the same gateway, can never read the whole platform's usage."""
    import ast
    from pathlib import Path

    app = Path(pages.__file__).resolve().parents[2]
    scoped = set()
    for path in app.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", getattr(node.func, "attr", None)) == "issue_xtm_jwt"
                and any(keyword.arg == "scope" for keyword in node.keywords)
            ):
                scoped.add(path.relative_to(app).as_posix())
    assert scoped == {"api/v1/ai_gateway_usage.py"}
    assert client.ISSUER_USAGE_SCOPE not in Path(app, "llm", "gateway_provider.py").read_text(encoding="utf-8")


async def test_the_scoped_jwt_is_refused_to_a_reader_without_the_right(monkeypatch):
    _serve(monkeypatch, _integration())
    gw = await pages._gateway(None, _user(), "x")

    assert "scope" not in jwt.decode(gw.bearer(_user()), options={"verify_signature": False})
    with pytest.raises(PermissionError):
        gw.bearer(_user(), platform_wide=True)


async def test_a_403_without_the_gateways_policy_code_stays_a_refusal(monkeypatch):
    """The phrase alone, outside ``error.message`` of a ``policy_denied``, decides nothing."""
    body = {"detail": "usage reads are not enabled policy_denied"}

    def _answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, stream=httpx.ByteStream(json.dumps(body).encode()))

    monkeypatch.setattr(client, "probe_transport", lambda: httpx.MockTransport(_answer))

    with pytest.raises(client.AIGatewayUsageError) as raised:
        await client.get_usage_summary(_BASE, "t", platform_wide=True, since=0)

    assert raised.value.kind == "refused"
    assert raised.value.upstream_code is None


def test_the_base_url_drops_a_trailing_v1():
    assert client.normalize_base_url("https://gw.example.com/v1/") == "https://gw.example.com"
