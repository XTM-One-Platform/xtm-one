"""MCP client self-registration off by default (#7117), on an upgraded installation, against PostgreSQL.

The ``w7117dcroff1`` revision is loaded from its file: a migration must keep
meaning what it meant on the day it ran.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import mcp_oauth
from app.core import security_options as so
from app.core.config import settings
from app.core.database import Base, get_db
from app.models.oauth_client import OAuthClient
from app.models.platform_settings import PlatformSettings
from app.models.user import User
from app.services import security_options as service
from tests.scratch_database import scratch_database

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_REVISION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "w7117dcroff1_mcp_self_registration_off.py"
_TABLES = [table for table in Base.metadata.sorted_tables if table.name != "embeddings"]
_OPTION = "mcp_dcr_enabled"
_CALLBACK = "https://editor.example/callback"
_VERIFIER = "v" * 43


def _run(sync_conn: Any, step: str) -> None:
    spec = importlib.util.spec_from_file_location("w7117dcroff1", _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(revision, step)()


async def _migrate(db: Any, step: str = "upgrade") -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(_run, step)


async def _insert_settings(db: Any, options: str | None) -> uuid.UUID:
    row_id = uuid.uuid4()
    async with db.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO platform_settings (id, created_at, updated_at, security_options) "
                "VALUES (:id, now(), now(), CAST(:options AS JSON))"
            ),
            {"id": str(row_id), "options": options},
        )
    return row_id


async def _stored(db: Any, row_id: uuid.UUID) -> Any:
    async with db.engine.connect() as conn:
        return (
            await conn.execute(select(PlatformSettings.security_options).where(PlatformSettings.id == row_id))
        ).scalar_one()


async def test_only_a_stored_on_is_cleared() -> None:
    cases: dict[str, tuple[str | None, Any]] = {
        "never set": (None, None),
        "json null": ("null", None),
        "empty": ("{}", {}),
        "not an object": ("[true]", [True]),
        "on alone": ('{"mcp_dcr_enabled": true}', None),
        "on among others": (
            '{"mcp_dcr_enabled": true, "min_password_length": 12, "of_a_newer_release": [1]}',
            {"min_password_length": 12, "of_a_newer_release": [1]},
        ),
        "off": ('{"mcp_dcr_enabled": false, "mcp_cimd_enabled": true}', {_OPTION: False, "mcp_cimd_enabled": True}),
        "others": ('{"mcp_outbound_dcr_enabled": true}', {"mcp_outbound_dcr_enabled": True}),
    }
    async with scratch_database("dcr_off_rows", tables=[Base.metadata.tables["platform_settings"]]) as db:
        row = await _insert_settings(db, None)
        for name, (options, expected) in cases.items():
            async with db.engine.begin() as conn:
                await conn.execute(
                    text("UPDATE platform_settings SET security_options = CAST(:options AS JSON)"), {"options": options}
                )
            # Run twice, the second finds nothing to clear, then undone: nothing comes back.
            for step in ("upgrade", "upgrade", "downgrade"):
                await _migrate(db, step)
                assert await _stored(db, row) == expected, (name, step)


async def test_a_database_without_the_table_is_left_alone() -> None:
    async with scratch_database("dcr_off_empty", tables=[]) as db:
        await _migrate(db)


async def test_an_upgraded_installation_keeps_its_clients_and_an_administrator_may_turn_it_on_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_op(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _code(_code: str) -> dict[str, Any]:
        return {
            "client_id": "mcp-before",
            "redirect_uri": _CALLBACK,
            "code_challenge": mcp_oauth._hash_code_verifier(_VERIFIER),
            "code_challenge_method": "S256",
            "user_id": str(uuid.UUID(int=1)),
        }

    async def _refresh(_token: str) -> dict[str, Any]:
        return {"client_id": "mcp-before", "user_id": str(uuid.UUID(int=1))}

    # The codes and the refresh tokens live in Redis, which holds nothing of the option.
    monkeypatch.setattr(mcp_oauth, "enforce_rate_limit", _no_op)
    monkeypatch.setattr(mcp_oauth, "_store_refresh_token", _no_op)
    monkeypatch.setattr(mcp_oauth, "_consume_auth_code", _code)
    monkeypatch.setattr(mcp_oauth, "_consume_refresh_token", _refresh)
    monkeypatch.setattr("app.services.audit.log_audit", _no_op)
    monkeypatch.setitem(settings.__pydantic_private__, "_environment_fields", frozenset())
    monkeypatch.setattr(settings, _OPTION, type(settings).model_fields[_OPTION].default)

    async with scratch_database("dcr_off_upgrade", tables=_TABLES, extensions=("vector",)) as db:
        row = await _insert_settings(db, '{"mcp_dcr_enabled": true}')
        async with db.sessions() as session:
            session.add(OAuthClient(client_id="mcp-before", client_name="Editor", redirect_uris=[_CALLBACK]))
            await session.commit()

        async def _session() -> Any:
            async with db.sessions() as session:
                yield session

        async def _publish() -> None:
            async with db.sessions() as session:
                so.publish_stored(await service.read_stored_security_options(session))

        server = FastAPI()
        server.include_router(mcp_oauth.router, prefix="/mcp/oauth")
        server.include_router(mcp_oauth.well_known_router, prefix="/.well-known")
        server.dependency_overrides[get_db] = _session

        async with httpx.AsyncClient(transport=httpx.ASGITransport(server), base_url="https://xtm.example") as client:

            async def register() -> int:
                answer = await client.post("/mcp/oauth/register", json={"redirect_uris": [_CALLBACK]})
                return answer.status_code

            try:
                await _publish()
                assert so.security_option(_OPTION) is True and await register() == 201

                await _migrate(db)
                await _publish()
                assert so.security_option(_OPTION) is False and await register() == 403
                metadata = (await client.get("/.well-known/oauth-authorization-server")).json()
                assert "registration_endpoint" not in metadata

                # The client registered before the upgrade signs in and refreshes.
                consent = await client.get(
                    "/mcp/oauth/authorize",
                    params={
                        "response_type": "code",
                        "client_id": "mcp-before",
                        "redirect_uri": _CALLBACK,
                        "code_challenge": mcp_oauth._hash_code_verifier(_VERIFIER),
                    },
                )
                assert consent.status_code == 200 and "Editor" in consent.text
                for grant in (
                    {"grant_type": "authorization_code", "code": "c", "code_verifier": _VERIFIER},
                    {"grant_type": "refresh_token", "refresh_token": "r"},
                ):
                    token = await client.post("/mcp/oauth/token", data={**grant, "client_id": "mcp-before"})
                    assert token.status_code == 200 and token.json()["access_token"], token.text

                # An administrator turns it on again. A later upgrade runs only the
                # revisions after this one, so the choice stays stored.
                async with db.sessions() as session:
                    await service.update_security_options(
                        session, {_OPTION: True}, user=User(email="admin@example.com")
                    )
                    await session.commit()
                await _publish()
                assert await _stored(db, row) == {_OPTION: True} and await register() == 201
            finally:
                so.reset_snapshot()
