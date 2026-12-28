# SPDX-License-Identifier: Apache-2.0

"""MCP clients an administrator registers by hand (#7217), against PostgreSQL."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import mcp_clients, mcp_oauth
from app.core.config import settings
from app.core.database import Base
from app.models.audit_log import AuditLog
from app.models.oauth_client import OAuthClient
from app.models.user import User
from app.services import mcp_client_access
from app.services import oauth_client_registry as registry
from tests.scratch_database import scratch_database

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TABLES = [table for table in Base.metadata.sorted_tables if table.name != "embeddings"]
_REDIRECT = "https://n8n.example/rest/oauth2-credential/callback"


@asynccontextmanager
async def _platform() -> AsyncIterator[tuple[Any, User]]:
    async with (
        scratch_database("mcp_clients_by_hand", tables=_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        admin = User(email="admin@example.test", hashed_password="x", full_name="Admin", is_active=True, role="admin")
        session.add(admin)
        await session.commit()
        yield session, admin


async def _register(session: Any, admin: User, *, name: str = "n8n", uris: list[str] | None = None) -> dict[str, Any]:
    body = mcp_clients.McpClientCreate(name=name, redirect_uris=uris or [_REDIRECT])
    return await mcp_clients.register_mcp_client(body, admin, session)


async def test_a_client_is_registered_listed_and_removed_with_self_registration_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mcp_dcr_enabled", False)
    async with _platform() as (session, admin):
        client = await _register(session, admin, name="  n8n \n production ", uris=[_REDIRECT, _REDIRECT, " "])
        assert client["client_id"].startswith(registry.ADMIN_CLIENT_PREFIX)
        assert (client["client_name"], client["kind"]) == ("n8n production", "admin_registered")
        assert client["redirect_uris"] == [_REDIRECT] and client["last_authorization"] is None

        row = (await session.execute(select(OAuthClient))).scalar_one()
        # Public, and no scope: a request for ``openid`` is granted none.
        assert (row.client_secret_hash, row.token_endpoint_auth_method, row.scope) == (None, "none", None)
        assert mcp_oauth._granted_oidc_scope("openid email", row) == ""

        assert [c["client_id"] for c in await mcp_clients.list_registered_clients(admin, session)] == [row.client_id]
        await mcp_clients.remove_mcp_client(row.client_id, admin, session)
        assert await mcp_clients.list_registered_clients(admin, session) == []
        with pytest.raises(HTTPException) as gone:
            await mcp_clients.remove_mcp_client(row.client_id, admin, session)
        assert gone.value.status_code == 404

        audits = (await session.execute(select(AuditLog).order_by(AuditLog.created_at))).scalars().all()
        assert [(entry.action, entry.entity_type, entry.user_id) for entry in audits] == [
            ("create", "mcp_oauth_client", admin.id),
            ("delete", "mcp_oauth_client", admin.id),
        ]
        assert all((entry.details or {})["client_id"] == client["client_id"] for entry in audits)


async def test_the_cap_on_self_registration_never_counts_or_evicts_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_dcr_max_clients", 2)
    async with _platform() as (session, admin):
        by_hand = (await _register(session, admin))["client_id"]
        start = datetime(2026, 12, 1, tzinfo=UTC)
        # The oldest row of all, which the eviction would take first.
        row = (await session.execute(select(OAuthClient))).scalar_one()
        row.created_at = start - timedelta(days=30)
        session.add(OAuthClient(client_id="mcp-1", redirect_uris=[], created_at=start))
        await session.commit()

        async def ids() -> set[str]:
            return set((await session.execute(select(OAuthClient.client_id))).scalars())

        # One self-registered client of two: there is room.
        await mcp_oauth._evict_oldest_clients_if_full(session)
        assert await ids() == {by_hand, "mcp-1"}

        session.add(OAuthClient(client_id="mcp-2", redirect_uris=[], created_at=start + timedelta(days=1)))
        await session.commit()
        await mcp_oauth._evict_oldest_clients_if_full(session)
        assert await ids() == {by_hand, "mcp-2"}


@pytest.mark.parametrize(
    ("name", "uris"),
    [
        ("", [_REDIRECT]),
        ("\u200b", [_REDIRECT]),
        ("n" * 201, [_REDIRECT]),
        ("n8n", [" "]),
        ("n8n", [f"{_REDIRECT}/{index}" for index in range(11)]),
        ("n8n", ["http://n8n.example/callback"]),
        ("n8n", ["ftp://localhost/callback"]),
        ("n8n", [f"{_REDIRECT}#fragment"]),
        ("n8n", [f"https://n8n.example/{'c' * 512}"]),
        ("n8n", [_REDIRECT, "javascript:alert(1)"]),
    ],
)
async def test_a_registration_that_could_not_sign_in_is_refused(name: str, uris: list[str]) -> None:
    async with _platform() as (session, admin):
        with pytest.raises(HTTPException) as refused:
            await _register(session, admin, name=name, uris=uris)
        assert refused.value.status_code == 400
        assert (await session.execute(select(OAuthClient))).first() is None
        assert (await session.execute(select(AuditLog))).first() is None


async def test_it_authorizes_a_person_and_exchanges_the_code_with_pkce(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_dcr_enabled", False)
    codes: dict[str, dict[str, Any]] = {}
    refreshes: list[dict[str, Any]] = []

    async def store_code(code: str, **data: Any) -> None:
        codes[code] = data

    async def consume_code(code: str) -> dict[str, Any] | None:
        return codes.pop(code, None)

    async def store_refresh(_hash: str, **data: Any) -> None:
        refreshes.append(data)

    async def not_refused(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(mcp_oauth, "_store_auth_code", store_code)
    monkeypatch.setattr(mcp_oauth, "_consume_auth_code", consume_code)
    monkeypatch.setattr(mcp_oauth, "_store_refresh_token", store_refresh)
    monkeypatch.setattr(mcp_client_access, "grant_refused", not_refused)
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    async with _platform() as (session, admin):
        client_id = (await _register(session, admin))["client_id"]
        row = await mcp_oauth._load_client(
            session,
            client_id,
            None,  # type: ignore[arg-type]
            redirect_uri=_REDIRECT,
            code_challenge_method="S256",
        )
        assert row is not None
        target = await mcp_oauth._grant_authorization_code(
            session,
            user=admin,
            client_row=row,
            client_id=client_id,
            redirect_uri=_REDIRECT,
            state="s",
            code_challenge=challenge,
            code_challenge_method="S256",
            resource="",
            request=None,  # type: ignore[arg-type]
            login_method="mcp_oauth_session",
        )
        assert target.startswith(f"{_REDIRECT}?code=")
        (code,) = codes
        answer = await mcp_oauth._handle_authorization_code(
            {"code": code, "code_verifier": verifier, "client_id": client_id, "redirect_uri": _REDIRECT}, session
        )
        body = json.loads(bytes(answer.body))
        assert answer.status_code == 200 and body["access_token"] and body["refresh_token"] and "id_token" not in body
        assert [data["client_id"] for data in refreshes] == [client_id]


async def test_the_consent_page_names_it_and_says_who_registered_it() -> None:
    client = OAuthClient(client_id=f"{registry.ADMIN_CLIENT_PREFIX}1", client_name="<b>n8n</b>", redirect_uris=[])
    shown: dict[str, Any] = dict(mcp_oauth._client_presentation(client, client.client_id, _REDIRECT))
    page = mcp_oauth._consent_html(**shown)
    assert "<strong>&lt;b&gt;n8n&lt;/b&gt;</strong>" in page
    assert "An administrator of this platform registered it." in page and "<strong>n8n.example</strong>." in page
    assert "unverified" not in page and "It calls itself" not in page
