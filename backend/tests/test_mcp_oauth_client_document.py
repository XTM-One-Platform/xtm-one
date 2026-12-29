"""This platform's own Client ID Metadata Document, presented to a remote MCP server (#7215).

Two XTM One platforms run here in one process: a small network routes a request
by its ``Host`` to one of them, and ``BASE_URL`` is that platform's for the time
of the request. Neither reaches the real network.
"""

from __future__ import annotations

import socket
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.api import oauth_callbacks
from app.api.v1 import mcp_oauth, mcp_servers
from app.api.v1.schemas.mcp_server import MCPOAuthDiscoveryRequest
from app.core.base_path import BasePathMiddleware
from app.core.config import settings
from app.core.database import get_db
from app.core.security import decrypt_value, encrypt_value
from app.integrations import oauth as oauth_flow
from app.models.mcp_server import MCPServer
from app.services import mcp_oauth_clients, mcp_oauth_discovery
from app.services.mcp_oauth_discovery import (
    MCPOAuthClientSetup,
    MCPOAuthDiscoveryError,
    client_document,
    client_document_url,
    ensure_mcp_oauth_client,
    forget_dynamic_client,
    stored_client_document,
)
from app.services.token_refresh import _do_refresh_mcp

HERE = "https://here.example"
REMOTE = "https://remote.example"
REMOTE_MCP = f"{REMOTE}/mcp/xtm"
DOCUMENT = "/api/oauth/client-metadata.json"
PUBLIC_ADDRESS = "93.184.215.14"


class _Redis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool | None:
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.kv.pop(key, None)

    async def getdel(self, key: str) -> str | None:
        return self.kv.pop(key, None)

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hset(self, key: str, field: str, value: str) -> None:
        self.hashes.setdefault(key, {})[field] = value

    async def expire(self, key: str, seconds: int) -> bool:
        return True


class _Db:
    """No row is found: the remote platform knows no client."""

    def __init__(self) -> None:
        self.commits = 0

    def in_transaction(self) -> bool:
        return False

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, _statement: Any) -> SimpleNamespace:
        return SimpleNamespace(scalar_one_or_none=lambda: None)


def _platform() -> FastAPI:
    app = FastAPI()
    app.include_router(oauth_callbacks.router, prefix="/api/oauth")
    app.include_router(mcp_oauth.router, prefix="/mcp/oauth")
    app.include_router(mcp_oauth.well_known_router, prefix="/.well-known")
    app.dependency_overrides[get_db] = _Db
    return app


class _Network(httpx.AsyncBaseTransport):
    """``platforms``: the ``BASE_URL`` answering for each host. ``requests``: what was asked."""

    def __init__(self) -> None:
        self.app: httpx.AsyncBaseTransport = httpx.ASGITransport(_platform())
        self.addresses = {"here.example": PUBLIC_ADDRESS, "remote.example": PUBLIC_ADDRESS}
        self.platforms = {"here.example": HERE, "remote.example": REMOTE}
        self.requests: list[str] = []
        self.answers: dict[str, httpx.Response] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.headers["host"]
        url = f"{request.method} {host}{request.url.path}"
        self.requests.append(url)
        if url in self.answers:
            return self.answers[url]
        if host not in self.platforms:
            raise httpx.ConnectError("unreachable", request=request)
        before, settings.base_url = settings.base_url, self.platforms[host]
        try:
            return await self.app.handle_async_request(request)
        finally:
            settings.base_url = before

    def asked(self, url: str) -> bool:
        return url in self.requests


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> _Network:
    fake, redis = _Network(), _Redis()
    addresses = fake.addresses

    class _Client(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = fake
            super().__init__(*args, **kwargs)

    async def _getaddrinfo(host: str, port: int) -> list[Any]:
        if host not in addresses:
            raise OSError("unknown host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addresses[host], port))]

    async def _no_op(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _branding(_db: Any) -> SimpleNamespace:
        return SimpleNamespace(name="Acme AI")

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr("app.core.redis._shared_client", redis)
    monkeypatch.setattr(mcp_oauth_clients, "_getaddrinfo", _getaddrinfo)
    monkeypatch.setattr("app.integrations.token_endpoint._resolve", _getaddrinfo)
    monkeypatch.setattr(mcp_oauth_clients, "enforce_rate_limit", _no_op)
    monkeypatch.setattr(mcp_oauth, "enforce_rate_limit", _no_op)
    monkeypatch.setattr(mcp_oauth, "log_audit", _no_op)
    monkeypatch.setattr(mcp_oauth, "get_branding", _branding)
    monkeypatch.setattr("app.services.branding.get_branding", _branding)
    monkeypatch.setattr(oauth_callbacks, "get_cached_branding", lambda: SimpleNamespace(name="Acme AI"))
    monkeypatch.setattr(settings, "base_url", HERE)
    monkeypatch.setattr(settings, "base_path", "")
    monkeypatch.setattr(settings, "mcp_dcr_enabled", False)
    monkeypatch.setattr(settings, "mcp_cimd_enabled", True)
    monkeypatch.setattr(settings, "mcp_outbound_dcr_enabled", True)
    return fake


def _server(**overrides: Any) -> MCPServer:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "name": "Remote",
        "transport": "streamable_http",
        "auth_mode": "oauth",
        "url": REMOTE_MCP,
        "oauth_status": "disconnected",
    }
    return MCPServer(**{**values, **overrides})


def _connected(client_id: str, **overrides: Any) -> MCPServer:
    """A server whose client and endpoints are stored."""
    return _server(
        client_id_enc=encrypt_value(client_id),
        authorize_url=f"{REMOTE}/mcp/oauth/authorize",
        token_url=f"{REMOTE}/mcp/oauth/token",
        oauth_resource=REMOTE_MCP,
        **overrides,
    )


def _client_id(srv: MCPServer) -> str:
    assert srv.client_id_enc is not None
    return decrypt_value(srv.client_id_enc)


def _registration_answers(network: _Network, *, documents: bool | None = None) -> None:
    """The remote server registers clients, and may say it accepts documents."""
    metadata: dict[str, Any] = {
        "issuer": REMOTE,
        "authorization_endpoint": f"{REMOTE}/mcp/oauth/authorize",
        "token_endpoint": f"{REMOTE}/mcp/oauth/token",
        "registration_endpoint": f"{REMOTE}/mcp/oauth/register",
    }
    if documents is not None:
        metadata["client_id_metadata_document_supported"] = documents
    network.answers["GET remote.example/.well-known/oauth-authorization-server"] = httpx.Response(200, json=metadata)
    network.answers["POST remote.example/mcp/oauth/register"] = httpx.Response(201, json={"client_id": "mcp-new"})


# ── The document ─────────────────────────────────────────────────────────────


async def test_the_document_is_public_and_passes_this_platforms_own_validator(network: _Network) -> None:
    async with httpx.AsyncClient() as client:
        answer = await client.get(f"{HERE}{DOCUMENT}")
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "application/json"
    assert answer.headers["cache-control"] == "public, max-age=3600"
    document = answer.json()
    # Nothing of the instance beyond its name and its redirect URI.
    assert document == {
        "client_id": f"{HERE}{DOCUMENT}",
        "client_name": "Acme AI",
        "redirect_uris": [f"{HERE}/api/oauth/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "application_type": "web",
        "token_endpoint_auth_method": "none",
    }
    kept = mcp_oauth_clients.validate_metadata_document(document["client_id"], document)
    assert kept["redirect_uris"] == [f"{HERE}/api/oauth/callback"]


def test_the_application_serves_it_with_no_credential_and_no_license() -> None:
    from app.main import UNLICENSED_ALLOWED_PREFIXES, application

    (route,) = [route for route in application.routes if isinstance(route, APIRoute) and route.path == DOCUMENT]
    assert route.methods == {"GET"} and route.dependant.dependencies == []
    assert DOCUMENT.startswith(UNLICENSED_ALLOWED_PREFIXES)


@pytest.mark.parametrize("name", ["", "\u202e", "A\u202eB\n" + "x" * 500, "\ufb01" * 200])
def test_any_platform_name_makes_an_acceptable_document(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(settings, "base_url", HERE)
    document = client_document(name)
    assert document is not None
    assert mcp_oauth_clients.validate_metadata_document(document["client_id"], document)["client_name"]


async def test_a_platform_on_plain_http_has_no_document(network: _Network) -> None:
    network.platforms["here.example"] = "http://here.example"
    async with httpx.AsyncClient() as client:
        assert (await client.get(f"http://here.example{DOCUMENT}")).status_code == 404


@pytest.mark.parametrize("asked", ["/xtm-one/api/oauth/client-metadata.json", DOCUMENT], ids=["kept", "stripped"])
async def test_the_document_carries_the_base_path(
    network: _Network, monkeypatch: pytest.MonkeyPatch, asked: str
) -> None:
    """Whether the proxy forwards the prefix or strips it, the document names the public URL."""
    monkeypatch.setattr(settings, "base_path", "/xtm-one")
    network.platforms["here.example"] = f"{HERE}/xtm-one"
    network.app = httpx.ASGITransport(BasePathMiddleware(_platform(), base_path="/xtm-one"))
    async with httpx.AsyncClient() as client:
        document = (await client.get(f"{HERE}{asked}")).json()
    assert document["client_id"] == f"{HERE}/xtm-one{DOCUMENT}"
    assert document["redirect_uris"] == [f"{HERE}/xtm-one/api/oauth/callback"]


# ── One XTM One to another whose self-registration is off ─────────────────────


async def test_one_platform_connects_to_another_that_registers_no_client(
    network: _Network, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = SimpleNamespace(id=uuid.uuid4(), email="ada@remote.example", full_name="Ada")

    async def _signed_in(_request: Any, _db: Any) -> SimpleNamespace:
        return user

    monkeypatch.setattr(mcp_oauth, "_resolve_session_user", _signed_in)
    srv, db = _server(), _Db()

    assert await ensure_mcp_oauth_client(db, srv) == MCPOAuthClientSetup(document_presented=True)
    assert _client_id(srv) == f"{HERE}{DOCUMENT}"
    assert srv.client_secret_enc is None and srv.dcr_registered_at is None
    assert not network.asked("POST remote.example/mcp/oauth/register")

    authorize_url = await oauth_flow.build_authorize_url_for_mcp_server(srv, "user-1")
    request = {key: values[0] for key, values in parse_qs(urlsplit(authorize_url).query).items()}
    assert request["resource"] == REMOTE_MCP
    async with httpx.AsyncClient() as browser:
        consent = await browser.get(authorize_url)
        assert consent.status_code == 200, consent.text
        assert "<strong>here.example</strong> wants to access" in consent.text
        assert "Acme AI" in consent.text
        granted = await browser.post(f"{REMOTE}/mcp/oauth/authorize/session", json=request)
    callback = urlsplit(granted.json()["redirect_url"])
    assert f"{callback.scheme}://{callback.netloc}{callback.path}" == f"{HERE}/api/oauth/callback"

    answer = parse_qs(callback.query)
    state = await oauth_flow.get_state_data(answer["state"][0])
    assert state is not None
    tokens = await oauth_flow.exchange_code_for_tokens_with_mcp_server(
        srv, answer["code"][0], code_verifier=state["code_verifier"]
    )
    assert tokens["access_token"] and tokens["refresh_token"]

    # The connection then refreshes, and its next authorization keeps the client.
    srv.access_token_enc = encrypt_value(tokens["access_token"])
    srv.refresh_token_enc = encrypt_value(tokens["refresh_token"])
    client_before = srv.client_id_enc
    async with httpx.AsyncClient() as http:
        assert await _do_refresh_mcp(srv, http) is True
    assert decrypt_value(srv.refresh_token_enc) != tokens["refresh_token"]
    assert await ensure_mcp_oauth_client(db, srv) == MCPOAuthClientSetup()
    assert srv.client_id_enc == client_before


async def test_a_platform_under_a_base_path_connects_too(network: _Network, monkeypatch: pytest.MonkeyPatch) -> None:
    # The middleware reads the prefix it was built with, the remote platform has none.
    here = httpx.ASGITransport(BasePathMiddleware(_platform(), base_path="/xtm-one"))
    network.platforms["here.example"] = f"{HERE}/xtm-one"
    remote, original = network.app, network.handle_async_request

    async def _route(request: httpx.Request) -> httpx.Response:
        network.app = here if request.headers["host"] == "here.example" else remote
        return await original(request)

    monkeypatch.setattr(network, "handle_async_request", _route)
    monkeypatch.setattr(settings, "base_url", f"{HERE}/xtm-one")
    srv = _server()
    assert (await ensure_mcp_oauth_client(_Db(), srv)).document_presented is True
    assert _client_id(srv) == f"{HERE}/xtm-one{DOCUMENT}"
    assert network.asked(f"GET here.example/xtm-one{DOCUMENT}")


async def test_client_ids_configured_by_hand_only_cover_the_document_too(
    network: _Network, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch off means every client ID is typed: the document is not presented by itself."""
    monkeypatch.setattr(settings, "mcp_outbound_dcr_enabled", False)
    srv = _server()
    with pytest.raises(MCPOAuthDiscoveryError, match="disabled on this platform") as refused:
        await ensure_mcp_oauth_client(_Db(), srv)
    assert f"configure {HERE}{DOCUMENT} as the client ID. Or register this platform by hand" in str(refused.value)
    assert srv.client_id_enc is None

    # Typed by hand, the document's URL connects.
    srv.client_id_enc = encrypt_value(f"{HERE}{DOCUMENT}")
    assert await ensure_mcp_oauth_client(_Db(), srv) == MCPOAuthClientSetup()
    assert srv.authorize_url == f"{REMOTE}/mcp/oauth/authorize"


# ── The other ways to get a client ───────────────────────────────────────────


@pytest.mark.parametrize("documents", [None, False])
async def test_a_server_that_accepts_no_document_registers_the_platform(
    network: _Network, documents: bool | None
) -> None:
    _registration_answers(network, documents=documents)
    srv = _server()
    assert await ensure_mcp_oauth_client(_Db(), srv) == MCPOAuthClientSetup(registered=True)
    assert _client_id(srv) == "mcp-new" and srv.dcr_registered_at is not None
    assert not network.asked(f"GET here.example{DOCUMENT}")


def _private(network: _Network, monkeypatch: pytest.MonkeyPatch) -> None:
    network.addresses["here.example"] = "10.0.0.8"


def _plain_http(network: _Network, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "base_url", "http://here.example")


def _behind_an_access_proxy(network: _Network, monkeypatch: pytest.MonkeyPatch) -> None:
    network.answers[f"GET here.example{DOCUMENT}"] = httpx.Response(302, headers={"Location": "https://sso.example"})


_Unreadable = Callable[[_Network, pytest.MonkeyPatch], None]
UNREADABLE = pytest.mark.parametrize("unreadable", [_private, _plain_http, _behind_an_access_proxy])


@UNREADABLE
async def test_a_platform_whose_document_cannot_be_read_still_registers(
    network: _Network, monkeypatch: pytest.MonkeyPatch, unreadable: _Unreadable
) -> None:
    _registration_answers(network, documents=True)
    unreadable(network, monkeypatch)
    srv = _server()
    assert await ensure_mcp_oauth_client(_Db(), srv) == MCPOAuthClientSetup(registered=True)
    assert _client_id(srv) == "mcp-new"


@UNREADABLE
@pytest.mark.parametrize("registration", [True, False], ids=["registration-refused", "registration-off-here"])
async def test_without_registration_the_error_says_to_register_by_hand(
    network: _Network, monkeypatch: pytest.MonkeyPatch, unreadable: _Unreadable, registration: bool
) -> None:
    unreadable(network, monkeypatch)
    monkeypatch.setattr(settings, "mcp_outbound_dcr_enabled", registration)
    srv, db = _server(), _Db()
    with pytest.raises(MCPOAuthDiscoveryError) as refused:
        await ensure_mcp_oauth_client(db, srv)
    message = str(refused.value)
    assert f"could not read its own ({settings.base_url}{DOCUMENT})" in message
    assert "Register this platform by hand on the remote server" in message
    assert f"{settings.base_url}/api/oauth/callback" in message and "client ID" in message
    assert srv.client_id_enc is None and db.commits == 0


async def test_an_error_does_not_speak_of_documents_where_none_is_accepted(
    network: _Network, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registration_answers(network)
    monkeypatch.setattr(settings, "mcp_outbound_dcr_enabled", False)
    with pytest.raises(MCPOAuthDiscoveryError, match=r"disabled on this platform\. Register this platform by hand"):
        await ensure_mcp_oauth_client(_Db(), _server())


# ── Existing connections ─────────────────────────────────────────────────────


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "typed-by-hand"])
async def test_an_existing_connection_keeps_its_client(network: _Network, registered: bool) -> None:
    srv = _connected("mcp-before", dcr_registered_at=datetime.now(UTC) if registered else None)
    before = (srv.client_id_enc, srv.dcr_registered_at)
    assert await ensure_mcp_oauth_client(_Db(), srv) == MCPOAuthClientSetup()
    assert (srv.client_id_enc, srv.dcr_registered_at) == before
    assert not network.asked(f"GET here.example{DOCUMENT}")


async def test_a_document_is_neither_forgotten_nor_taken_for_a_registration(network: _Network) -> None:
    srv = _connected(f"{HERE}{DOCUMENT}", oauth_status="connected")
    assert stored_client_document(srv) == f"{HERE}{DOCUMENT}"
    assert await forget_dynamic_client(_Db(), srv) is False
    assert srv.client_id_enc and srv.oauth_status == "connected"
    for other in (
        _connected("mcp-before"),
        _connected("https://app.example/client.json"),
        _connected(f"{HERE}{DOCUMENT}", client_secret_enc=encrypt_value("s")),
        _server(),
        _server(client_id_enc="not encrypted"),
    ):
        assert stored_client_document(other) is None


@pytest.mark.parametrize(
    ("client_id", "registered", "told"),
    [
        ("mcp-minted", True, (True, True, False)),
        (f"{HERE}{DOCUMENT}", False, (True, False, True)),
        ("typed-by-hand", False, (True, False, False)),
        (None, False, (False, False, False)),
    ],
    ids=["registered", "document", "by-hand", "none"],
)
@pytest.mark.parametrize("automatic", [True, False])
def test_the_response_tells_how_a_server_got_its_client(
    monkeypatch: pytest.MonkeyPatch,
    client_id: str | None,
    registered: bool,
    told: tuple[bool, bool, bool],
    automatic: bool,
) -> None:
    monkeypatch.setattr(settings, "mcp_outbound_dcr_enabled", automatic)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    srv = _server(
        client_id_enc=encrypt_value(client_id) if client_id else None,
        dcr_registered_at=now if registered else None,
        enabled=True,
        hide_from_chat=False,
        is_company_managed=False,
        is_public_catalog=False,
        created_at=now,
        updated_at=now,
    )
    response = mcp_servers._to_response(srv, can_manage=False)
    assert (response.has_client_id, response.dcr_registered, response.uses_client_document) == told
    assert response.automatic_client_setup is automatic


async def test_a_document_is_kept_while_the_servers_metadata_cannot_be_read(network: _Network) -> None:
    del network.platforms["remote.example"]
    srv = _connected(f"{HERE}{DOCUMENT}")
    assert await ensure_mcp_oauth_client(_Db(), srv) == MCPOAuthClientSetup()
    assert _client_id(srv) == f"{HERE}{DOCUMENT}"


async def test_a_server_that_stops_accepting_documents_registers_the_platform(network: _Network) -> None:
    _registration_answers(network, documents=False)
    srv = _connected(f"{HERE}{DOCUMENT}")
    assert await ensure_mcp_oauth_client(_Db(), srv) == MCPOAuthClientSetup(registered=True)
    assert _client_id(srv) == "mcp-new"


async def test_a_platform_that_moved_presents_its_document_at_its_new_address(network: _Network) -> None:
    srv = _connected(f"https://before.example{DOCUMENT}")
    assert await ensure_mcp_oauth_client(_Db(), srv) == MCPOAuthClientSetup(document_presented=True)
    assert _client_id(srv) == client_document_url() == f"{HERE}{DOCUMENT}"


async def test_offline_access_is_asked_for_a_client_a_document_describes(
    network: _Network, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _discover(**_kwargs: Any) -> mcp_oauth_discovery.OAuthEndpoints:
        return mcp_oauth_discovery.OAuthEndpoints(offline_access_supported=True, client_document_supported=True)

    monkeypatch.setattr(mcp_oauth_discovery, "discover_oauth_endpoints", _discover)
    srv = _connected(f"{HERE}{DOCUMENT}", scopes="mcp:tools")
    assert await ensure_mcp_oauth_client(_Db(), srv) == MCPOAuthClientSetup(offline_access_added=True)
    assert srv.scopes == "mcp:tools offline_access"


# ── What the form reads ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("public", "automatic", "supported"),
    [(True, True, True), (False, True, True), (True, False, False)],
    ids=["document", "guessed-registration", "by-hand-only"],
)
async def test_the_form_is_told_whether_a_client_is_obtained_automatically(
    network: _Network, monkeypatch: pytest.MonkeyPatch, public: bool, automatic: bool, supported: bool
) -> None:
    async def _no_op(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("app.core.rate_limit.enforce_rate_limit", _no_op)
    monkeypatch.setattr(mcp_servers, "checked_relay_group_id", _no_op)
    monkeypatch.setattr(settings, "mcp_outbound_dcr_enabled", automatic)
    if not public:
        _private(network, monkeypatch)
    discover: Any = mcp_servers.discover_mcp_oauth
    found = await discover(
        MCPOAuthDiscoveryRequest(url=REMOTE_MCP), request=None, user=SimpleNamespace(id=uuid.uuid4()), db=_Db()
    )
    assert found.supports_dynamic_registration is supported
    # A guessed registration endpoint is not offered where the document is enough.
    assert (found.registration_url is None) is (public and automatic)
    assert found.registration_url_advertised is (public and automatic)
