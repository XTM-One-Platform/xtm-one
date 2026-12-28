"""A saved OAuth default reaches the integrations already on that app, over real rows (#7127).

An integration on the administrator's app keeps a copy of its credentials.
Saving the default brings the copies in line in the same transaction
(``integration_state.sync_admin_oauth_app``), so a sign-in and a token refresh
send the new secret; the startup repair does it for the copies an earlier save
left behind. The token endpoint is ``httpx.MockTransport`` and accepts the new
secret only.

``integration``-marked and skips when PostgreSQL is unreachable, like its
neighbours; the temporary database is the shared ``tests/scratch_database.py``.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import null, select, update

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api.v1.schemas.settings import OAuthDefaultRequest
from app.api.v1.settings import upsert_oauth_default
from app.core.security import decrypt_json, decrypt_stored_value, decrypt_value, encrypt_value
from app.integrations import oauth
from app.models.audit_log import AuditLog
from app.models.integration import Integration
from app.models.integration_user_credential import IntegrationUserCredential
from app.models.oauth_default import OAuthDefault
from app.models.user import User
from app.services import token_refresh
from app.services.integration_state import repair_admin_oauth_copies
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PROVIDER = "linkedin"
APP = "admin-app"
OLD, NEW = "old-secret", "new-secret"


def _integration(owner: User, name: str, **values) -> Integration:
    row = {
        "user_id": owner.id,
        "provider": PROVIDER,
        "auth_type": "oauth",
        "name": name,
        "client_id_enc": encrypt_value(APP),
        "client_secret_enc": encrypt_value(OLD),
        "uses_admin_oauth_credentials": True,
        "token_url": "https://tokens.example.com/token",
        "access_token_enc": encrypt_value("access"),
        "refresh_token_enc": encrypt_value("refresh"),
        "token_expires_at": datetime.now(UTC) - timedelta(minutes=1),
        "status": "connected",
    }
    return Integration(**(row | values))


@asynccontextmanager
async def _platform(monkeypatch, *, default_secret: str = OLD, default_extra: dict | None = None, **integrations: dict):
    """The scratch sessions, the administrator and the seeded integrations' ids."""
    backoffs: list[str] = []
    monkeypatch.setattr(token_refresh, "clear_refresh_cooldown", AsyncMock(side_effect=backoffs.append))
    async with scratch_database(
        "oauth_default_sync", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as scratch:
        async with scratch.sessions() as db:
            admin = User(
                email=f"admin-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x", full_name="admin", role="admin"
            )
            db.add(admin)
            await db.flush()
            db.add(
                OAuthDefault(
                    provider=PROVIDER,
                    client_id_enc=encrypt_value(APP),
                    client_secret_enc=encrypt_value(default_secret),
                    extra_config_enc=encrypt_value(json.dumps(default_extra)) if default_extra else None,
                )
            )
            rows = {name: _integration(admin, name, **values) for name, values in integrations.items()}
            db.add_all(rows.values())
            await db.flush()
            # An insert records False for None: a row from before the column is written after it.
            legacy = [
                rows[name].id for name, v in integrations.items() if v.get("uses_admin_oauth_credentials", 1) is None
            ]
            await db.execute(
                update(Integration).where(Integration.id.in_(legacy)).values(uses_admin_oauth_credentials=null())
            )
            await db.commit()
        yield scratch.sessions, admin, {name: row.id for name, row in rows.items()}, backoffs


async def _save(sessions, admin, **fields):
    async with sessions() as db:
        return await upsert_oauth_default(
            body=OAuthDefaultRequest(provider=PROVIDER, **fields), request=None, user=admin, db=db
        )


async def _read(sessions, integration_id) -> Integration:
    async with sessions() as db:
        return (await db.execute(select(Integration).where(Integration.id == integration_id))).scalar_one()


def _token_endpoint(request: httpx.Request) -> httpx.Response:
    form = parse_qs(request.content.decode())
    if form.get("client_secret") != [NEW]:
        return httpx.Response(401, json={"error": "invalid_client"})
    return httpx.Response(200, json={"access_token": "fresh", "refresh_token": "fresh-refresh", "expires_in": 3600})


def _client(**_options) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(_token_endpoint))


@pytest.mark.asyncio
async def test_a_rotated_secret_signs_in_and_refreshes(monkeypatch):
    monkeypatch.setattr(oauth, "egress_client", _client)
    monkeypatch.setattr(oauth, "assert_token_endpoint_allowed", AsyncMock())
    monkeypatch.setattr(token_refresh, "_token_endpoint_allowed", AsyncMock(return_value=True))
    async with _platform(monkeypatch, recorded={}, legacy={"uses_admin_oauth_credentials": None}) as platform:
        sessions, admin, ids, backoffs = platform
        with pytest.raises(httpx.HTTPStatusError):
            await oauth.exchange_code_for_tokens_with_integration(await _read(sessions, ids["recorded"]), "code")

        saved = await _save(sessions, admin, client_secret=NEW)

        assert (saved.integrations_updated, saved.integrations_to_reauthorize) == (2, 0)
        assert set(backoffs) == {token_refresh.refresh_cooldown_key(str(row_id)) for row_id in ids.values()}
        for row_id in ids.values():
            row = await _read(sessions, row_id)
            assert (row.status, decrypt_value(row.access_token_enc)) == ("connected", "access")
            tokens = await oauth.exchange_code_for_tokens_with_integration(row, "code")
            assert tokens["access_token"] == "fresh"
            async with _client() as http:
                assert await token_refresh._refresh_stored_integration(row_id, http) is True
            assert decrypt_value((await _read(sessions, row_id)).access_token_enc) == "fresh"
        async with sessions() as db:
            (audit,) = (await db.execute(select(AuditLog).where(AuditLog.entity_type == "oauth_default"))).scalars()
        assert audit.details["integrations_updated"] == 2


@pytest.mark.asyncio
async def test_an_integration_on_its_own_app_is_never_touched(monkeypatch):
    own = {"client_id_enc": encrypt_value("own-app"), "client_secret_enc": encrypt_value("own-secret")}
    async with _platform(
        monkeypatch,
        own=own | {"uses_admin_oauth_credentials": False},
        legacy_own=own | {"uses_admin_oauth_credentials": None},
        # Its owner typed the administrator's client id: recorded as their own app.
        same_id={"uses_admin_oauth_credentials": False},
        other_provider={"provider": "slack"},
    ) as (sessions, admin, ids, _backoffs):
        before = {name: await _read(sessions, row_id) for name, row_id in ids.items()}
        await _save(sessions, admin, client_secret=NEW)
        saved = await _save(sessions, admin, client_id="next-app")
        await repair_admin_oauth_copies()

        assert (saved.integrations_updated, saved.integrations_to_reauthorize) == (0, 0)
        for name, row_id in ids.items():
            row = await _read(sessions, row_id)
            for column in ("client_id_enc", "client_secret_enc", "access_token_enc", "status"):
                assert getattr(row, column) == getattr(before[name], column), (name, column)


@pytest.mark.asyncio
async def test_a_new_client_id_asks_for_a_new_sign_in(monkeypatch):
    async with _platform(
        monkeypatch,
        default_extra={"tenant_id": "old-tenant"},
        signed_in={"extra_config_enc": encrypt_value(json.dumps({"tenant_id": "old-tenant", "kept": "mine"}))},
        legacy={"uses_admin_oauth_credentials": None},
        never_signed_in={"access_token_enc": None, "refresh_token_enc": None, "status": "configured"},
        people_only={"access_token_enc": None, "refresh_token_enc": None, "status": "configured"},
    ) as (sessions, admin, ids, _backoffs):
        async with sessions() as db:
            db.add(
                IntegrationUserCredential(
                    integration_id=ids["people_only"],
                    user_id=admin.id,
                    access_token_enc=encrypt_value("theirs"),
                    status="connected",
                )
            )
            await db.commit()

        saved = await _save(
            sessions, admin, client_id="next-app", client_secret=NEW, extra_config={"tenant_id": "new-tenant"}
        )

        assert (saved.integrations_updated, saved.integrations_to_reauthorize) == (4, 3)
        for row_id in ids.values():
            row = await _read(sessions, row_id)
            assert decrypt_value(row.client_id_enc) == "next-app"
            assert decrypt_value(row.client_secret_enc) == NEW
            assert row.uses_admin_oauth_credentials is True
            assert (row.status, row.access_token_enc, row.refresh_token_enc) == ("configured", None, None)
        signed_in = await _read(sessions, ids["signed_in"])
        assert decrypt_json(signed_in.extra_config_enc) == {"tenant_id": "new-tenant", "kept": "mine"}
        async with sessions() as db:
            assert (await db.execute(select(IntegrationUserCredential))).scalars().all() == []


@pytest.mark.asyncio
async def test_the_webhook_secret_of_the_default_never_reaches_an_integration(monkeypatch):
    """It signs the provider's shared address; an integration's addresses check its own secret."""
    own = encrypt_value(json.dumps({"webhook_secret": "own-hook", "kept": "mine"}))
    # Equal to the default's: what an integration holds is its own, however it got there.
    same = encrypt_value(json.dumps({"webhook_secret": "shared-hook"}))
    async with _platform(
        monkeypatch,
        default_extra={"webhook_secret": "shared-hook"},
        own={"extra_config_enc": own},
        same={"extra_config_enc": same},
        none={},
    ) as (sessions, admin, ids, _backoffs):
        before = {"own": own, "same": same, "none": None}

        saved = await _save(sessions, admin, client_secret=NEW)
        assert saved.integrations_updated == 3
        for name, row_id in ids.items():
            assert (await _read(sessions, row_id)).extra_config_enc == before[name], name

        saved = await _save(sessions, admin, client_id="next-app", extra_config={"webhook_secret": "next-hook"})
        assert saved.integrations_to_reauthorize == 3
        for name, row_id in ids.items():
            assert (await _read(sessions, row_id)).extra_config_enc == before[name], name


@pytest.mark.asyncio
async def test_a_sign_in_suspended_for_the_old_secret_is_tried_again(monkeypatch):
    refused = {"status": "reauthorize", "status_reason": token_refresh._CLIENT_REJECTED_REASON}
    dead = {"status": "reauthorize", "status_reason": token_refresh._DEAD_GRANT_REASON}
    async with _platform(monkeypatch, refused=refused, dead=dead) as (sessions, admin, ids, _backoffs):
        await _save(sessions, admin, client_secret=NEW)
        assert (await _read(sessions, ids["refused"])).status == "error"
        # The provider ended this grant: another secret does not bring it back.
        assert (await _read(sessions, ids["dead"])).status == "reauthorize"


@pytest.mark.asyncio
async def test_a_vault_reference_stays_a_reference(monkeypatch):
    reference = "vault://secret/data/linkedin#client_secret"
    async with _platform(monkeypatch, row={}) as (sessions, _admin, ids, _backoffs):
        async with sessions() as db:
            default = (await db.execute(select(OAuthDefault))).scalar_one()
            default.client_secret_enc = encrypt_value(reference)
            await db.commit()
        assert await repair_admin_oauth_copies() == 1
        assert decrypt_stored_value((await _read(sessions, ids["row"])).client_secret_enc) == reference


@pytest.mark.asyncio
async def test_startup_repairs_stale_copies_without_ending_a_sign_in(monkeypatch):
    former = {"client_id_enc": encrypt_value("former-app")}
    async with _platform(
        monkeypatch,
        default_secret=NEW,
        stale={},
        former_signed_in=former,
        former_signed_out=former | {"access_token_enc": None, "refresh_token_enc": None, "status": "configured"},
    ) as (sessions, _admin, ids, _backoffs):
        assert await repair_admin_oauth_copies() == 2
        assert await repair_admin_oauth_copies() == 0

        stale = await _read(sessions, ids["stale"])
        assert (decrypt_value(stale.client_secret_enc), stale.status) == (NEW, "connected")
        # Its tokens still work on the former app: only its owner or a client id change ends them.
        kept = await _read(sessions, ids["former_signed_in"])
        assert (decrypt_value(kept.client_id_enc), kept.status) == ("former-app", "connected")
        moved = await _read(sessions, ids["former_signed_out"])
        assert (decrypt_value(moved.client_id_enc), decrypt_value(moved.client_secret_enc)) == (APP, NEW)
