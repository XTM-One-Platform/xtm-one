"""MCP server headers the HTTP client refuses to send are refused where they are
saved, and named when a stored one is tested. No message ever quotes a value.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import h11
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import deps
from app.api.v1 import mcp_servers as mcp_api
from app.api.v1.schemas.mcp_server import MCPServerResponse
from app.core.database import get_db
from app.core.http_headers import headers_problem
from app.core.security import encrypt_value
from app.models.mcp_server import MCPServer
from app.services import mcp_user_credentials

SECRET = "s3cr3t-token"

BAD_HEADERS = [
    pytest.param({"Authorization:": SECRET}, '"Authorization:"', id="colon"),
    pytest.param({"X Api Key": SECRET}, '"X..."', id="space"),
    pytest.param({"": SECRET}, "cannot be empty", id="empty-name"),
    pytest.param({"X-Clé": SECRET}, '"X-Cl..."', id="non-ascii-name"),
    pytest.param({"Authorization\n": SECRET}, "a line break", id="trailing-newline-name"),
    pytest.param({"Authorization": f"Bearer {SECRET}\n"}, '"Authorization"', id="newline-value"),
    pytest.param({"Authorization": f"Bearer\x00{SECRET}"}, "a control character", id="nul-value"),
    pytest.param({"Authorization": f"Bearer {SECRET}é"}, "a non-ASCII character", id="non-ascii-value"),
    pytest.param({"Authorization": f" {SECRET}"}, "starts or ends with", id="padded-value"),
]


@pytest.mark.parametrize("headers, fragment", BAD_HEADERS)
def test_a_bad_header_is_named_and_its_value_never_quoted(headers, fragment):
    problem = headers_problem(headers)

    assert problem is not None
    assert fragment in problem
    assert SECRET not in problem


@pytest.mark.parametrize(
    "headers",
    [
        None,
        {},
        {"Authorization": f"Bearer {SECRET}"},
        {"X-Api-Key": "", "x_custom.header~1": "a\tb"},
        # Not the value sent: judged once resolved.
        {"Authorization": "vault://main/équipe/mcp#token"},
    ],
)
def test_sendable_headers_pass(headers):
    assert headers_problem(headers) is None


@pytest.mark.parametrize(
    "name, value",
    [("Authorization:", "v"), ("X Api Key", "v"), ("A", "v "), ("A", "a\nb"), ("A", "é"), ("É", "v")],
)
def test_what_is_refused_could_not_have_been_sent(name, value):
    with pytest.raises((h11.LocalProtocolError, UnicodeError)):
        request = httpx.Request("GET", "https://mcp.example.com/", headers={name: value})
        h11.Connection(h11.CLIENT).send(h11.Request(method="GET", target="/", headers=request.headers.raw))
    assert headers_problem({name: value}) is not None


def test_a_header_line_typed_as_a_name_does_not_quote_what_follows_it():
    problem = headers_problem({f"Authorization: Bearer {SECRET}": "x"})

    assert problem is not None
    assert '"Authorization:..."' in problem
    assert SECRET not in problem


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


class _FakeDb:
    def __init__(self):
        self.added: list[object] = []
        self.commits = 0

    def in_transaction(self):
        return True

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        return None

    async def commit(self):
        self.commits += 1

    async def refresh(self, _obj):
        return None

    async def rollback(self):
        return None


def _client(monkeypatch):
    user = SimpleNamespace(
        id=uuid.uuid4(), email="owner@example.com", full_name="Owner", role="user", is_admin=False
    )
    db = _FakeDb()

    async def _log_audit(_db, **_kwargs):
        return None

    def _to_response(row, **_kwargs):
        now = datetime.now(UTC).isoformat()
        return MCPServerResponse(
            id=str(uuid.uuid4()),
            name=row.name,
            transport=row.transport,
            enabled=True,
            created_at=now,
            updated_at=now,
        )

    monkeypatch.setattr(mcp_api, "log_audit", _log_audit)
    monkeypatch.setattr(mcp_api, "_to_response", _to_response)

    app = FastAPI()
    app.include_router(mcp_api.router, prefix="/api/v1/mcp-servers")
    app.dependency_overrides[deps.get_current_user] = lambda: user
    app.dependency_overrides[deps.require_agentic_ai] = lambda: None

    async def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    return TestClient(app), db


def _stored_server(monkeypatch, headers):
    srv = MCPServer(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="remote",
        transport="streamable_http",
        url="https://mcp.example.com/mcp",
        headers_enc=encrypt_value(json.dumps(headers)),
        auth_mode="headers",
        is_company_managed=False,
    )

    async def _get_entity(*_args, **_kwargs):
        return srv

    async def _no_groups(*_args, **_kwargs):
        return []

    async def _no_credential(*_args, **_kwargs):
        return None

    monkeypatch.setattr(mcp_api, "get_manageable_entity", _get_entity)
    monkeypatch.setattr(mcp_api, "get_user_group_ids", _no_groups)
    monkeypatch.setattr(mcp_user_credentials, "credential_for_runtime", _no_credential)
    return srv


def _assert_refused(response, fragment):
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_http_header"
    assert fragment in detail["message"]
    assert SECRET not in response.text


@pytest.mark.parametrize("headers, fragment", BAD_HEADERS)
def test_create_refuses_a_bad_header(monkeypatch, headers, fragment):
    client, db = _client(monkeypatch)

    response = client.post(
        "/api/v1/mcp-servers",
        json={
            "name": "remote",
            "transport": "streamable_http",
            "url": "https://mcp.example.com/mcp",
            "headers": headers,
        },
    )

    _assert_refused(response, fragment)
    assert db.added == [] and db.commits == 0


@pytest.mark.parametrize("headers, fragment", BAD_HEADERS)
def test_update_refuses_a_bad_header_and_keeps_the_stored_ones(monkeypatch, headers, fragment):
    client, db = _client(monkeypatch)
    srv = _stored_server(monkeypatch, {"Authorization": "Bearer kept"})
    before = srv.headers_enc

    response = client.put(f"/api/v1/mcp-servers/{srv.id}", json={"name": "renamed", "headers": headers})

    _assert_refused(response, fragment)
    assert (srv.name, srv.headers_enc, db.commits) == ("remote", before, 0)


def test_config_import_reports_the_bad_header_and_imports_the_rest(monkeypatch):
    client, db = _client(monkeypatch)

    async def _allow(*_args, **_kwargs):
        return None

    monkeypatch.setattr(mcp_api, "assert_allowed_async", _allow)
    monkeypatch.setattr(mcp_api, "assert_server_url_allowed", _allow)
    remote = {"transport": "streamable_http", "url": "https://mcp.example.com/mcp"}

    response = client.post(
        "/api/v1/mcp-servers/import/config",
        json={
            "servers": [
                {**remote, "name": "bad", "headers": {"Authorization:": SECRET}},
                {**remote, "name": "good", "headers": {"Authorization": SECRET}},
            ]
        },
    )

    assert response.status_code == 200
    [failed] = response.json()["failed"]
    assert failed["name"] == "bad"
    assert '"Authorization:"' in failed["error"]
    assert SECRET not in response.text
    assert [server.name for server in db.added] == ["good"]


def test_testing_a_stored_bad_header_names_it_without_connecting(monkeypatch):
    client, _db = _client(monkeypatch)
    srv = _stored_server(monkeypatch, {"Authorization:": SECRET})

    async def _connected(*_args, **_kwargs):
        raise AssertionError("a request that cannot be written was attempted")

    monkeypatch.setattr("app.tools.mcp_client.MCPManager.test_connection", _connected)

    response = client.post(f"/api/v1/mcp-servers/{srv.id}/test")

    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert 'Invalid HTTP header name "Authorization:"' in response.json()["message"]
    assert SECRET not in response.text
