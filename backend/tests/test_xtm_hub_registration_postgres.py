"""XTM One's registration with the XTM Hub against a real database.

The Hub is a fake ``xtm_hub_graphql``; everything else is real: the stored
registration (encrypted, bound to its Hub and platform id), the heartbeat's
compare-and-set (a check that started before a new registration never
overwrites or deletes it), the platform id changing under a registration,
and the API routes (admin gate, 422 before anything is sent, a refused or
failed registration writing nothing, the token never served, audit entries).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper
from app.api import deps
from app.api.v1 import xtm_hub_registration as routes
from app.api.v1.platform_settings_helpers import get_platform_settings
from app.core.config import settings
from app.core.database import get_db
from app.core.security import decrypt_value
from app.integrations.providers import xtm_hub as hub
from app.models.audit_log import AuditLog
from app.models.user import User
from app.models.xtm_hub_registration import (
    SINGLETON_ID,
    STATUS_LOST_CONNECTIVITY,
    STATUS_NEEDS_REREGISTRATION,
    STATUS_REGISTERED,
    XtmHubRegistration,
)
from app.services import xtm_hub_registration as registration
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


_HUB = "https://hub.example.com"
# Computed, so no literal looks like a credential to a secret scanner.
_TOKEN = str(uuid.uuid5(uuid.NAMESPACE_URL, "test:xtm-hub-platform-token"))
_NEW_TOKEN = str(uuid.uuid5(uuid.NAMESPACE_URL, "test:xtm-hub-platform-token-2"))


@pytest.fixture(autouse=True)
def _xtm_one_mode(monkeypatch):
    """The check endpoint and the reachability probe are XTM One mode's: the mode of these tests."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    registration.forget_reachability()
    yield
    registration.forget_reachability()


class _FakeHub:
    """Answers every registration check with ``status`` (or ``err``) and records the calls.

    ``organization`` is the name the Hub gives in its answer (none when ``None``); ``extra`` is
    whatever else it sends back with it.
    """

    def __init__(
        self,
        status: str | None = "active",
        err: str | None = None,
        organization: str | None = None,
        extra: dict | None = None,
    ):
        self.status, self.err, self.calls = status, err, []
        self.organization, self.extra = organization, extra or {}
        self.queries: list[str] = []
        self.during_call = None

    async def __call__(self, base_url, query, variables, action):
        self.calls.append((base_url, variables))
        self.queries.append(query)
        if self.during_call is not None:
            hook, self.during_call = self.during_call, None
            await hook()
        if self.err:
            return None, self.err
        answer: dict = {"status": self.status, **self.extra}
        if self.organization is not None:
            answer["organizationName"] = self.organization
        return {"refreshPlatformRegistrationConnectivityStatus": answer}, None


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("xtmhubreg", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _admin(sessions) -> User:
    async with sessions() as db:
        user = User(email="admin@acme.one.test", full_name="Ada Admin", role="admin", is_active=True)
        db.add(user)
        await db.commit()
        return user


async def _registration(sessions) -> XtmHubRegistration | None:
    async with sessions() as db:
        return await db.get(XtmHubRegistration, SINGLETON_ID)


async def _register(sessions, monkeypatch, token: str = _TOKEN) -> XtmHubRegistration:
    monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))
    async with sessions() as db:
        row = await registration.register(db, hub_url=_HUB, token=token)
        await db.commit()
        return row


@pytest.mark.asyncio
async def test_a_confirmed_registration_is_stored_encrypted_and_bound(monkeypatch):
    async with _database() as sessions:
        # When
        await _register(sessions, monkeypatch)

        # Then
        stored = await _registration(sessions)
        async with sessions() as db:
            platform_id = (await get_platform_settings(db)).id
        assert stored is not None
        assert (stored.hub_url, stored.platform_id, stored.status, stored.generation) == (
            _HUB,
            platform_id,
            STATUS_REGISTERED,
            1,
        )
        assert _TOKEN not in stored.token_enc
        assert decrypt_value(stored.token_enc) == _TOKEN
        assert stored.last_check_result == "active"


@pytest.mark.parametrize(
    ("status", "err", "message"),
    [
        ("inactive", None, "The XTM Hub did not confirm this registration."),
        ("not_found", None, "The XTM Hub did not confirm this registration."),
        (None, hub._NOT_A_HUB, "The XTM Hub did not confirm this registration."),
        (None, hub._UNREACHABLE, "The XTM Hub could not be reached."),
    ],
    ids=["inactive", "not-found", "not-a-hub", "unreachable"],
)
@pytest.mark.asyncio
async def test_an_unconfirmed_registration_writes_nothing(monkeypatch, status, err, message):
    async with _database() as sessions:
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub(status, err))
        async with sessions() as db:
            with pytest.raises(registration.RegistrationRefusedError) as refused:
                await registration.register(db, hub_url=_HUB, token=_TOKEN)
            await db.commit()
        assert str(refused.value).startswith(message)
        assert await _registration(sessions) is None


@pytest.mark.asyncio
async def test_registering_again_replaces_the_token_and_bumps_the_generation(monkeypatch):
    async with _database() as sessions:
        await _register(sessions, monkeypatch)
        await _register(sessions, monkeypatch, token=_NEW_TOKEN)
        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.generation, decrypt_value(stored.token_enc)) == (2, _NEW_TOKEN)


@pytest.mark.parametrize(
    ("status", "err", "expected_status", "expected_result"),
    [
        ("active", None, STATUS_REGISTERED, "active"),
        ("inactive", None, STATUS_LOST_CONNECTIVITY, "inactive"),
        (None, hub._UNREACHABLE, STATUS_LOST_CONNECTIVITY, "unreachable"),
    ],
    ids=["active", "inactive", "unreachable"],
)
@pytest.mark.asyncio
async def test_the_heartbeat_records_the_hub_answer(monkeypatch, status, err, expected_status, expected_result):
    async with _database() as sessions:
        await _register(sessions, monkeypatch)
        fake = _FakeHub(status, err)
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)

        assert await registration.heartbeat() == expected_status

        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.status, stored.last_check_result) == (expected_status, expected_result)
        assert fake.calls[0][1]["input"]["token"] == _TOKEN


@pytest.mark.asyncio
async def test_a_registration_the_hub_no_longer_knows_is_forgotten_and_audited(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        await _register(sessions, monkeypatch)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("not_found"))

        assert await registration.heartbeat() is None

        assert await _registration(sessions) is None
        async with sessions() as db:
            entries = (
                (await db.execute(select(AuditLog).where(AuditLog.entity_type == "xtm_hub_registration")))
                .scalars()
                .all()
            )
        assert [(e.user_id, e.user_email, e.action) for e in entries] == [
            (admin.id, "system:xtm_hub_heartbeat", "delete")
        ]


@pytest.mark.asyncio
async def test_a_heartbeat_never_deletes_a_registration_made_while_it_ran(monkeypatch):
    async with _database() as sessions:
        await _register(sessions, monkeypatch)
        fake = _FakeHub("not_found")

        async def _register_again_meanwhile():
            # An admin registers again while the heartbeat waits on the Hub.
            async with sessions() as db:
                await db.execute(
                    update(XtmHubRegistration)
                    .where(XtmHubRegistration.id == SINGLETON_ID)
                    .values(generation=XtmHubRegistration.generation + 1)
                )
                await db.commit()

        fake.during_call = _register_again_meanwhile
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        await _admin(sessions)

        # The heartbeat reports the newer registration as it is, not the
        # forgetting it would have recorded, and audits no transition.
        assert await registration.heartbeat() == STATUS_REGISTERED

        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.generation, stored.status) == (2, STATUS_REGISTERED)
        async with sessions() as db:
            audited = (
                (await db.execute(select(AuditLog).where(AuditLog.entity_type == "xtm_hub_registration")))
                .scalars()
                .all()
            )
        assert audited == []


@pytest.mark.asyncio
async def test_registrations_at_once_each_get_their_own_generation(monkeypatch):
    async with _database() as sessions:
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))

        async def _one(token: str) -> int:
            async with sessions() as db:
                row = await registration.register(db, hub_url=_HUB, token=token)
                generation = row.generation
                await db.commit()
                return generation

        generations = await asyncio.gather(_one(_TOKEN), _one(_NEW_TOKEN))

        assert sorted(generations) == [1, 2]
        stored = await _registration(sessions)
        assert stored is not None
        assert stored.generation == 2


@pytest.mark.asyncio
async def test_a_registration_made_for_another_platform_id_sends_nothing(monkeypatch):
    async with _database() as sessions:
        await _register(sessions, monkeypatch)
        async with sessions() as db:
            await db.execute(
                update(XtmHubRegistration)
                .where(XtmHubRegistration.id == SINGLETON_ID)
                .values(platform_id=uuid.uuid4())
            )
            await db.commit()
        fake = _FakeHub("active")
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)

        assert await registration.heartbeat() == STATUS_NEEDS_REREGISTRATION
        assert await registration.heartbeat() == STATUS_NEEDS_REREGISTRATION

        assert fake.calls == []
        stored = await _registration(sessions)
        assert stored is not None
        assert stored.status == STATUS_NEEDS_REREGISTRATION


@pytest.mark.asyncio
async def test_the_heartbeat_restores_a_registration_once_the_platform_id_matches_again(monkeypatch):
    # The manual check and the heartbeat follow one rule: a registration whose
    # platform id matches again is the Hub's to confirm.
    async with _database() as sessions:
        await _register(sessions, monkeypatch)
        async with sessions() as db:
            platform_id = (await get_platform_settings(db)).id
            await db.execute(
                update(XtmHubRegistration)
                .where(XtmHubRegistration.id == SINGLETON_ID)
                .values(platform_id=uuid.uuid4())
            )
            await db.commit()
        fake = _FakeHub("active")
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        assert await registration.heartbeat() == STATUS_NEEDS_REREGISTRATION
        async with sessions() as db:
            await db.execute(
                update(XtmHubRegistration)
                .where(XtmHubRegistration.id == SINGLETON_ID)
                .values(platform_id=platform_id)
            )
            await db.commit()

        assert await registration.heartbeat() == STATUS_REGISTERED

        assert len(fake.calls) == 1
        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.status, stored.last_check_result) == (STATUS_REGISTERED, "active")


@pytest.mark.asyncio
async def test_the_heartbeat_holds_no_transaction_while_the_hub_answers(monkeypatch):
    async with _database() as sessions:
        await _register(sessions, monkeypatch)
        opened = []
        factory = registration.async_session

        @asynccontextmanager
        async def _recording():
            async with factory() as db:
                opened.append(db)
                yield db

        monkeypatch.setattr(registration, "async_session", _recording)
        fake = _FakeHub("active")
        during: list[bool] = []

        async def _look():
            during.extend(db.in_transaction() for db in opened)

        fake.during_call = _look
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)

        assert await registration.heartbeat() == STATUS_REGISTERED

        assert during == [False]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _app(user) -> FastAPI:
    application = FastAPI()
    application.include_router(routes.router, prefix="/api/v1/xtm-hub")
    application.dependency_overrides[deps.get_current_user] = lambda: user
    return application


@asynccontextmanager
async def _client(user) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=_app(user)), base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
async def test_only_admins_read_or_change_the_registration_and_anyone_reads_the_status(monkeypatch):
    # The status also says whether the Hub is reachable: a Hub that answers, not the real one.
    async def reachable(_base_url):
        return True

    monkeypatch.setattr(hub, "xtm_hub_is_reachable", reachable)
    registration.forget_reachability()
    async with _database() as _sessions:
        member = SimpleNamespace(id=uuid.uuid4(), is_admin=False, role="user", email="member@acme.one.test")
        async with _client(member) as client:
            assert (await client.get("/api/v1/xtm-hub/registration")).status_code == 403
            assert (await client.post("/api/v1/xtm-hub/registration", json={"hub_url": _HUB, "token": _TOKEN})).status_code == 403
            assert (await client.post("/api/v1/xtm-hub/registration/check")).status_code == 403
            assert (await client.delete("/api/v1/xtm-hub/registration")).status_code == 403
            status = await client.get("/api/v1/xtm-hub/registration/status")
        assert (status.status_code, status.json()) == (
            200,
            {
                "status": "unregistered",
                "hub_url": None,
                "default_hub_url": hub.xtm_hub_default_url(),
                "hub_reachable": True,
            },
        )


@pytest.mark.asyncio
async def test_check_now_records_the_answer_with_no_transaction_open_during_the_hub_call(monkeypatch):
    # As in production, the admin is loaded by the request's own session: the
    # transaction ended before the Hub call must leave it readable for the
    # audit entry written after it.
    async with _database() as sessions:
        admin_id = (await _admin(sessions)).id
        await _register(sessions, monkeypatch)
        opened = []

        async def _request_db():
            async with sessions() as db:
                opened.append(db)
                yield db

        async def _request_admin(db=Depends(get_db)):
            return await db.get(User, admin_id)

        application = FastAPI()
        application.include_router(routes.router, prefix="/api/v1/xtm-hub")
        application.dependency_overrides[get_db] = _request_db
        application.dependency_overrides[deps.get_current_user] = _request_admin
        fake = _FakeHub("inactive")
        during: list[bool] = []

        async def _look():
            during.extend(db.in_transaction() for db in opened)

        fake.during_call = _look
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
            response = await client.post("/api/v1/xtm-hub/registration/check")

        assert response.status_code == 200, response.text
        assert response.json()["status"] == STATUS_LOST_CONNECTIVITY
        assert during == [False]
        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.status, stored.last_check_result) == (STATUS_LOST_CONNECTIVITY, "inactive")
        async with sessions() as db:
            audits = (
                await db.execute(
                    select(AuditLog.user_id, AuditLog.action).where(
                        AuditLog.entity_type == "xtm_hub_registration", AuditLog.action == "update"
                    )
                )
            ).all()
        assert [(row.user_id, row.action) for row in audits] == [(admin_id, "update")]


@pytest.mark.parametrize(
    ("hub_status", "expected_status", "expected_action"),
    [("not_found", "unregistered", "delete"), ("inactive", STATUS_LOST_CONNECTIVITY, "update")],
    ids=["forgotten", "lost"],
)
@pytest.mark.asyncio
async def test_check_now_audits_a_forgotten_registration_as_the_heartbeat_does(
    monkeypatch, hub_status, expected_status, expected_action
):
    async with _database() as sessions:
        admin = await _admin(sessions)
        await _register(sessions, monkeypatch)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub(hub_status))
        async with _client(admin) as client:
            response = await client.post("/api/v1/xtm-hub/registration/check")

        assert (response.status_code, response.json()["status"]) == (200, expected_status)
        async with sessions() as db:
            actions = (
                (
                    await db.execute(
                        select(AuditLog.action).where(
                            AuditLog.entity_type == "xtm_hub_registration", AuditLog.user_id == admin.id
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert actions == [expected_action]


@pytest.mark.asyncio
async def test_an_invalid_body_is_a_422_and_reaches_no_hub(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        fake = _FakeHub("active")
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        async with _client(admin) as client:
            bad_token = await client.post("/api/v1/xtm-hub/registration", json={"hub_url": _HUB, "token": "nope"})
            plain_http = await client.post(
                "/api/v1/xtm-hub/registration", json={"hub_url": "http://hub.example.com", "token": _TOKEN}
            )
        assert (bad_token.status_code, plain_http.status_code) == (422, 422)
        assert fake.calls == []


@pytest.mark.asyncio
async def test_a_refused_registration_answers_a_fixed_sentence_and_writes_nothing(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("inactive"))
        async with _client(admin) as client:
            response = await client.post("/api/v1/xtm-hub/registration", json={"hub_url": _HUB, "token": _TOKEN})
        assert response.status_code == 400
        assert response.json() == {
            "detail": "The XTM Hub did not confirm this registration. Register again from the XTM Hub page."
        }
        assert await _registration(sessions) is None


@pytest.mark.asyncio
async def test_registering_serves_the_registration_but_never_the_token(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))
        async with _client(admin) as client:
            created = await client.post("/api/v1/xtm-hub/registration", json={"hub_url": _HUB, "token": _TOKEN})
            read = await client.get("/api/v1/xtm-hub/registration")
            forgotten = await client.delete("/api/v1/xtm-hub/registration")

        assert created.status_code == 200
        body = created.json()
        assert (body["status"], body["hub_url"], body["register_params"]["platform_identifier"]) == (
            "registered",
            _HUB,
            "xtmone",
        )
        for response in (created, read, forgotten):
            assert _TOKEN not in json.dumps(response.json())
        assert forgotten.json()["status"] == "unregistered"
        assert await _registration(sessions) is None
        async with sessions() as db:
            actions = (
                (
                    await db.execute(
                        select(AuditLog.action)
                        .where(AuditLog.entity_type == "xtm_hub_registration")
                        .order_by(AuditLog.created_at)
                    )
                )
                .scalars()
                .all()
            )
        assert actions == ["create", "delete"]


class _FakeAutoRegisterHub:
    """Answers ``autoRegisterPlatform`` with ``success`` (or ``err``) and records each call and its credential.

    The registration check that follows a stored registration is answered ``active`` (naming
    ``organization``) and recorded apart, in ``refreshes``.
    """

    def __init__(self, success: bool = True, err: str | None = None, organization: str | None = None):
        self.success, self.err, self.calls = success, err, []
        self.organization, self.refreshes = organization, []

    async def __call__(self, base_url, query, variables, action, **credentials):
        if "refreshPlatformRegistrationConnectivityStatus" in query:
            self.refreshes.append(variables)
            answer: dict = {"status": "active"}
            if self.organization is not None:
                answer["organizationName"] = self.organization
            return {"refreshPlatformRegistrationConnectivityStatus": answer}, None
        self.calls.append((base_url, query, variables, credentials))
        if self.err:
            return None, self.err
        return {"autoRegisterPlatform": {"success": self.success}}, None


def _auto_settings(monkeypatch, hub_url: str = _HUB) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "xtm_hub_default_url", hub_url)
    monkeypatch.setattr(settings, "base_url", "https://xtm-one.acme.one.test")
    monkeypatch.setattr(settings, "admin_email", "admin@acme.one.test")


@pytest.mark.asyncio
async def test_the_deployer_registers_the_platform_with_the_default_hub(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        async with sessions() as db:
            db.add(User(email="Analyst@Acme.One.Test", full_name="Ann Analyst", role="user", is_active=False))
            await db.commit()
            platform_id = (await get_platform_settings(db)).id
            await db.commit()
        _auto_settings(monkeypatch)
        from app.services import branding

        monkeypatch.setattr(branding, "get_cached_branding", lambda: SimpleNamespace(name="Acme XTM One"))
        fake = _FakeAutoRegisterHub()
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)

        async with _client(admin) as client:
            response = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": f" {_TOKEN.upper()} "})

        assert (response.status_code, response.content) == (204, b"")
        ((base_url, query, variables, credentials),) = fake.calls
        assert (base_url, query) == (_HUB, registration.AUTO_REGISTER_MUTATION)
        assert credentials == {"platform_token": (str(platform_id), _TOKEN)}
        assert variables == {
            "input": {
                "platform": {
                    "id": str(platform_id),
                    "url": "https://xtm-one.acme.one.test",
                    "title": "Acme XTM One",
                    "contract": "CE",
                    "version": registration.registration_platform_version(),
                },
                # The deactivated analyst counts; the bootstrap admin does not.
                "existing_users_count": 1,
            }
        }
        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.hub_url, stored.platform_id, stored.status) == (_HUB, platform_id, STATUS_REGISTERED)
        assert decrypt_value(stored.token_enc) == _TOKEN
        async with sessions() as db:
            audits = (
                await db.execute(
                    select(AuditLog.action, AuditLog.user_id).where(AuditLog.entity_type == "xtm_hub_registration")
                )
            ).all()
        assert [tuple(row) for row in audits] == [("create", admin.id)]


@pytest.mark.parametrize(
    ("fake", "message"),
    [
        (_FakeAutoRegisterHub(success=False), "The XTM Hub did not accept this registration"),
        (_FakeAutoRegisterHub(err=hub._REFUSED), "The XTM Hub did not accept this registration"),
        (_FakeAutoRegisterHub(err=hub._NOT_A_HUB), "The XTM Hub did not accept this registration"),
        (_FakeAutoRegisterHub(err=hub._UNREACHABLE), "The XTM Hub could not be reached"),
    ],
    ids=["not-a-success", "refused", "not-a-hub", "unreachable"],
)
@pytest.mark.asyncio
async def test_an_automatic_registration_the_hub_refuses_is_a_502_and_writes_nothing(monkeypatch, fake, message):
    async with _database() as sessions:
        admin = await _admin(sessions)
        _auto_settings(monkeypatch)
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        async with _client(admin) as client:
            response = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": _TOKEN})

        assert response.status_code == 502
        assert response.json()["detail"].startswith(message)
        assert await _registration(sessions) is None


@pytest.mark.asyncio
async def test_an_automatic_registration_is_refused_before_any_call(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        member = SimpleNamespace(id=uuid.uuid4(), is_admin=False, role="user", email="member@acme.one.test")
        fake = _FakeAutoRegisterHub()
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        _auto_settings(monkeypatch)
        async with _client(member) as client:
            not_admin = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": _TOKEN})
        async with _client(admin) as client:
            not_a_token = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": "nope"})
            no_token = await client.put("/api/v1/xtm-hub/registration/auto", json={})
            _auto_settings(monkeypatch, hub_url="http://hub.example.com")
            plain_http = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": _TOKEN})

        assert (not_admin.status_code, not_a_token.status_code, no_token.status_code, plain_http.status_code) == (
            403,
            400,
            422,
            502,
        )
        assert fake.calls == []
        assert await _registration(sessions) is None


# ---------------------------------------------------------------------------
# Who connected the platform and the Hub organization (XTM One mode)
# ---------------------------------------------------------------------------

_NEW_FIELDS = ("connected", "not_connected_reason", "connected_by_name", "connected_by_id", "hub_organization_name")


async def _connect(client, fake) -> dict:
    """Register through the route as the client's administrator; the response body."""
    response = await client.post("/api/v1/xtm-hub/registration", json={"hub_url": _HUB, "token": _TOKEN})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_the_administrator_who_registers_is_recorded_from_the_session_and_served_to_admins(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        async with _client(admin) as client:
            created = await _connect(client, None)
            read = (await client.get("/api/v1/xtm-hub/registration")).json()

        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.connected_by_id, stored.connected_by_name) == (admin.id, "Ada Admin")
        for body in (created, read):
            assert (body["connected_by_id"], body["connected_by_name"]) == (str(admin.id), "Ada Admin")
            assert (body["connected"], body["not_connected_reason"]) == (True, None)
            assert body["registered_at"] is not None
            assert body["last_check_at"] is not None


@pytest.mark.asyncio
async def test_a_body_or_hub_message_naming_another_user_or_organization_is_never_stored(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        other = uuid.uuid4()
        # The Hub answers with extra keys of its own, as the page's message could carry.
        fake = _FakeHub(
            "active",
            organization="Acme Corp",
            extra={"connectedBy": "Mallory", "connected_by_id": str(other), "userName": "Mallory"},
        )
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        async with _client(admin) as client:
            response = await client.post(
                "/api/v1/xtm-hub/registration",
                json={
                    "hub_url": _HUB,
                    "token": _TOKEN,
                    "connected_by_id": str(other),
                    "connected_by_name": "Mallory",
                    "organization_name": "Evil Corp",
                    "hub_organization_name": "Evil Corp",
                    "organizationName": "Evil Corp",
                },
            )

        assert response.status_code == 200, response.text
        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.connected_by_id, stored.connected_by_name) == (admin.id, "Ada Admin")
        # Only the Hub's own named organization, never the one the body carried.
        assert stored.hub_organization_name == "Acme Corp"
        assert "Mallory" not in json.dumps(response.json())
        assert "Evil Corp" not in json.dumps(response.json())


@pytest.mark.asyncio
async def test_a_registration_without_a_hub_organization_stores_none(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))
        async with _client(admin) as client:
            body = await _connect(client, None)
            # A body naming one does not give it one.
            again = await client.post(
                "/api/v1/xtm-hub/registration",
                json={"hub_url": _HUB, "token": _TOKEN, "hub_organization_name": "Evil Corp"},
            )
        assert body["hub_organization_name"] is None
        assert again.json()["hub_organization_name"] is None


@pytest.mark.asyncio
async def test_a_manual_registration_names_the_organization_from_its_own_confirmation(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        fake = _FakeHub("active", organization="Acme Corp")
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        async with _client(admin) as client:
            body = await _connect(client, fake)

        # The confirmation asks for the organization and stores it: no second Hub call.
        assert len(fake.calls) == 1
        assert all("organizationName" in query for query in fake.queries)
        assert body["hub_organization_name"] == "Acme Corp"
        stored = await _registration(sessions)
        assert stored is not None
        assert stored.hub_organization_name == "Acme Corp"


@pytest.mark.asyncio
async def test_a_check_follows_the_organization_the_hub_names_and_keeps_the_last_one_when_it_names_none(
    monkeypatch,
):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        async with _client(admin) as client:
            await _connect(client, None)

            monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Globex"))
            renamed = (await client.post("/api/v1/xtm-hub/registration/check")).json()

            # No name (and a blank one) in the answer: the last known one stays.
            monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))
            omitted = (await client.post("/api/v1/xtm-hub/registration/check")).json()
            monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="   "))
            blank = (await client.post("/api/v1/xtm-hub/registration/check")).json()

            # An answer that is not an active one does not rename it either.
            monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("inactive", organization="Initech"))
            lost = (await client.post("/api/v1/xtm-hub/registration/check")).json()

        assert renamed["hub_organization_name"] == "Globex"
        assert omitted["hub_organization_name"] == "Globex"
        assert blank["hub_organization_name"] == "Globex"
        assert (lost["status"], lost["hub_organization_name"]) == (STATUS_LOST_CONNECTIVITY, "Globex")
        assert (lost["connected"], lost["not_connected_reason"]) == (False, "connectivity_lost")


@pytest.mark.asyncio
async def test_the_heartbeat_follows_the_organization_the_hub_names(monkeypatch):
    async with _database() as sessions:
        await _register(sessions, monkeypatch)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Globex"))

        assert await registration.heartbeat() == STATUS_REGISTERED

        stored = await _registration(sessions)
        assert stored is not None
        assert stored.hub_organization_name == "Globex"


@pytest.mark.asyncio
async def test_registering_again_drops_the_previous_organization_and_person_until_the_refresh_names_them(
    monkeypatch,
):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        await _register(sessions, monkeypatch)
        async with sessions() as db:
            await db.execute(
                update(XtmHubRegistration).values(
                    connected_by_id=uuid.uuid4(), connected_by_name="Previous", hub_organization_name="Old Org"
                )
            )
            await db.commit()
        # The Hub names no organization for the new registration.
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))
        async with _client(admin) as client:
            body = await _connect(client, None)

        assert (body["connected_by_name"], body["hub_organization_name"]) == ("Ada Admin", None)


@pytest.mark.asyncio
async def test_forgetting_the_registration_clears_who_connected_and_the_organization(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        async with _client(admin) as client:
            await _connect(client, None)
            forgotten = (await client.delete("/api/v1/xtm-hub/registration")).json()
            registered_again = (await client.get("/api/v1/xtm-hub/registration")).json()

        assert await _registration(sessions) is None
        for body in (forgotten, registered_again):
            assert body["status"] == "unregistered"
            assert (body["connected"], body["not_connected_reason"]) == (False, None)
            assert (body["connected_by_id"], body["connected_by_name"], body["hub_organization_name"]) == (
                None,
                None,
                None,
            )


@pytest.mark.asyncio
async def test_a_registration_the_hub_no_longer_knows_loses_who_connected_and_the_organization(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        async with _client(admin) as client:
            await _connect(client, None)
            # The Hub still names an organization in its not_found answer: it is not stored.
            monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("not_found", organization="Acme Corp"))
            checked = (await client.post("/api/v1/xtm-hub/registration/check")).json()

        assert await _registration(sessions) is None
        assert checked["status"] == "unregistered"
        assert (checked["connected_by_name"], checked["hub_organization_name"]) == (None, None)


@pytest.mark.asyncio
async def test_a_platform_id_change_is_reported_as_not_connected_with_its_reason(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        async with _client(admin) as client:
            await _connect(client, None)
            async with sessions() as db:
                await db.execute(update(XtmHubRegistration).values(platform_id=uuid.uuid4()))
                await db.commit()
            fake = _FakeHub("active", organization="Globex")
            monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
            checked = (await client.post("/api/v1/xtm-hub/registration/check")).json()
            read = (await client.get("/api/v1/xtm-hub/registration")).json()

        assert fake.calls == []
        for body in (checked, read):
            assert body["status"] == STATUS_NEEDS_REREGISTRATION
            assert (body["connected"], body["not_connected_reason"]) == (False, "platform_id_changed")
            # Nothing was asked, so the stored organization is the last known one.
            assert body["hub_organization_name"] == "Acme Corp"


@pytest.mark.asyncio
async def test_the_member_wide_status_stays_coarse(monkeypatch):
    async def reachable(_base_url):
        return True

    monkeypatch.setattr(hub, "xtm_hub_is_reachable", reachable)
    async with _database() as sessions:
        admin = await _admin(sessions)
        member = SimpleNamespace(id=uuid.uuid4(), is_admin=False, role="user", email="member@acme.one.test")
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        async with _client(admin) as client:
            await _connect(client, None)
        async with _client(member) as client:
            status = (await client.get("/api/v1/xtm-hub/registration/status")).json()
            forbidden = await client.get("/api/v1/xtm-hub/registration")

        assert status == {
            "status": "registered",
            "hub_url": _HUB,
            "default_hub_url": hub.xtm_hub_default_url(),
            "hub_reachable": True,
        }
        assert forbidden.status_code == 403
        assert "Ada Admin" not in json.dumps(status)


@pytest.mark.asyncio
async def test_the_trial_deployer_registration_has_no_person_and_names_the_organization(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        _auto_settings(monkeypatch)
        fake = _FakeAutoRegisterHub(organization="Trial Org")
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        async with _client(admin) as client:
            response = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": _TOKEN})
            read = (await client.get("/api/v1/xtm-hub/registration")).json()

        assert response.status_code == 204
        assert len(fake.refreshes) == 1
        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.connected_by_id, stored.connected_by_name) == (None, None)
        assert stored.hub_organization_name == "Trial Org"
        assert (read["connected_by_name"], read["hub_organization_name"], read["connected"]) == (
            None,
            "Trial Org",
            True,
        )


@pytest.mark.asyncio
async def test_copilot_mode_serves_the_legacy_response_and_never_touches_the_new_columns(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(settings, "platform_mode", "copilot")
        fake = _FakeHub("active", organization="Acme Corp")
        monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
        async with _client(admin) as client:
            created = await _connect(client, fake)
            # Columns an XTM One install may have written: never read in Copilot mode.
            async with sessions() as db:
                await db.execute(
                    update(XtmHubRegistration).values(
                        connected_by_id=uuid.uuid4(), connected_by_name="Previous", hub_organization_name="Old Org"
                    )
                )
                await db.commit()
            read = (await client.get("/api/v1/xtm-hub/registration")).json()
            checked = (await client.post("/api/v1/xtm-hub/registration/check")).json()

        # The confirmation only: Copilot mode's check sends nothing, and no organization is asked.
        assert len(fake.calls) == 1
        assert all("organizationName" not in query for query in fake.queries)
        for body in (created, read, checked):
            assert body["status"] == "registered"
            assert [body[field] for field in _NEW_FIELDS] == [None] * len(_NEW_FIELDS)
        stored = await _registration(sessions)
        assert stored is not None
        # What the registration wrote of its own is untouched by the checks, and was never filled.
        assert (stored.connected_by_name, stored.hub_organization_name) == ("Previous", "Old Org")


@pytest.mark.asyncio
async def test_copilot_mode_registration_writes_neither_a_person_nor_an_organization(monkeypatch):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(settings, "platform_mode", "copilot")
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        async with _client(admin) as client:
            await _connect(client, None)
            status = (await client.get("/api/v1/xtm-hub/registration/status")).json()

        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.connected_by_id, stored.connected_by_name, stored.hub_organization_name) == (None, None, None)
        # Copilot mode sends nothing to the Hub: no reachability to report.
        assert status == {
            "status": "registered",
            "hub_url": _HUB,
            "default_hub_url": hub.xtm_hub_default_url(),
            "hub_reachable": None,
        }


class _SequenceHub:
    """Answers each registration check with the next ``(status, err, organization)``; the last one repeats."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    async def __call__(self, base_url, query, variables, action, **credentials):
        status, err, organization = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        if err:
            return None, err
        answer: dict = {"status": status}
        if organization is not None:
            answer["organizationName"] = organization
        return {"refreshPlatformRegistrationConnectivityStatus": answer}, None


@pytest.mark.parametrize(
    ("refresh", "expected_name"),
    [
        (("active", None, "Trial Org"), "Trial Org"),
        (("active", hub._UNREACHABLE, None), None),
        (("inactive", None, "Trial Org"), None),
        (("not_found", None, None), None),
        (("active", hub._REFUSED, None), None),
        (("active", None, None), None),
    ],
    ids=["named", "unreachable", "inactive", "not-found", "refused", "no-name"],
)
@pytest.mark.asyncio
async def test_the_refresh_after_an_automatic_registration_only_fills_in_the_organization(
    monkeypatch, refresh, expected_name
):
    async with _database() as sessions:
        admin = await _admin(sessions)
        _auto_settings(monkeypatch)
        auto = _FakeAutoRegisterHub()
        refreshes = _SequenceHub(refresh)

        async def _hub(base_url, query, variables, action, **credentials):
            if "autoRegisterPlatform" in query:
                return await auto(base_url, query, variables, action, **credentials)
            return await refreshes(base_url, query, variables, action)

        monkeypatch.setattr(hub, "xtm_hub_graphql", _hub)
        async with _client(admin) as client:
            response = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": _TOKEN})

        assert response.status_code == 204
        assert refreshes.calls == 1
        stored = await _registration(sessions)
        assert stored is not None
        assert (stored.status, stored.hub_organization_name) == (STATUS_REGISTERED, expected_name)


@pytest.mark.asyncio
async def test_a_failed_refresh_after_an_automatic_registration_never_fails_the_204(monkeypatch, caplog):
    async with _database() as sessions:
        admin = await _admin(sessions)
        _auto_settings(monkeypatch)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeAutoRegisterHub())

        async def _broken(_db):
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(registration, "refresh_after_registration", _broken)
        async with _client(admin) as client:
            response = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": _TOKEN})
            assert response.status_code == 204, response.text

        stored = await _registration(sessions)
        assert stored is not None
        assert "the organization refresh failed" in caplog.text
        assert (stored.status, stored.last_check_result) == (STATUS_REGISTERED, "active")


# ---------------------------------------------------------------------------
# The Hub origin of the SPA document's connect-src follows the stored registration
# ---------------------------------------------------------------------------


@pytest.fixture
def connect_origins(monkeypatch):
    """The Filigran Experience flag on, and the service's module-level snapshot reset around the test."""
    from app.services import xtm_hub_connect_origins as service

    monkeypatch.setattr(settings, "enabled_features", "FILIGRAN_EXPERIENCE")
    monkeypatch.setattr(settings, "xtm_hub_default_url", "https://hub.default.example.com")
    monkeypatch.setattr(service, "_registered_origin", None)
    monkeypatch.setattr(service, "_refreshed_at", 10**12)  # fresh: only the calls under test read
    monkeypatch.setattr(service, "_refresh_task", None)
    monkeypatch.setattr(service, "_started_generation", 0)
    monkeypatch.setattr(service, "_applied_generation", 0)
    return service


@pytest.mark.asyncio
async def test_the_refresh_reads_the_stored_hub_origin_and_drops_it_once_forgotten(monkeypatch, connect_origins):
    async with _database() as sessions:
        assert await connect_origins.refresh_xtm_hub_connect_origins() == ("https://hub.default.example.com",)

        await _register(sessions, monkeypatch)
        assert await connect_origins.refresh_xtm_hub_connect_origins() == ("https://hub.default.example.com", _HUB)

        async with sessions() as db:
            await registration.forget(db)
            await db.commit()
        assert await connect_origins.refresh_xtm_hub_connect_origins() == ("https://hub.default.example.com",)


@pytest.mark.asyncio
async def test_registering_forgetting_and_a_hub_that_forgot_us_move_the_hub_origin_by_themselves(
    monkeypatch, connect_origins
):
    async with _database() as sessions:
        admin = await _admin(sessions)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
        async with _client(admin) as client:
            await _connect(client, None)
            assert _HUB in connect_origins.xtm_hub_connect_origins()

            assert (await client.delete("/api/v1/xtm-hub/registration")).status_code == 200
            assert _HUB not in connect_origins.xtm_hub_connect_origins()

            await _connect(client, None)
            assert _HUB in connect_origins.xtm_hub_connect_origins()
            monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("not_found"))
            assert (await client.post("/api/v1/xtm-hub/registration/check")).json()["status"] == "unregistered"
            assert _HUB not in connect_origins.xtm_hub_connect_origins()

            monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active", organization="Acme Corp"))
            await _connect(client, None)
            assert _HUB in connect_origins.xtm_hub_connect_origins()
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("not_found"))
        assert await registration.heartbeat() is None
        assert _HUB not in connect_origins.xtm_hub_connect_origins()


@pytest.mark.asyncio
async def test_the_header_of_the_spa_document_carries_the_hub_origin_only_and_the_same_for_everyone(
    monkeypatch, connect_origins, tmp_path
):
    from starlette.testclient import TestClient

    import app.main as main_module
    from app.core.csp import ContentSecurityPolicyMiddleware

    frontend_dir = tmp_path / "frontend_dist"
    frontend_dir.mkdir()
    monkeypatch.setattr(settings, "content_security_policy_mode", "enforce")
    async with _database() as sessions:
        stored = await _register(sessions, monkeypatch)
        platform_id = stored.platform_id
        await connect_origins.refresh_xtm_hub_connect_origins()

        application = FastAPI()
        main_module._install_spa_catchall(application, frontend_dir)
        application.add_middleware(ContentSecurityPolicyMiddleware, spa_script_hashes=lambda: ())
        client = TestClient(application)
        anonymous = client.get("/").headers["content-security-policy"]
        signed_in = client.get("/", headers={"Authorization": "Bearer not-checked-here"}).headers[
            "content-security-policy"
        ]

    # Whoever asks gets the same policy: it is no authorization surface.
    assert anonymous == signed_in
    connect_src = next(part for part in anonymous.split(";") if part.split()[:1] == ["connect-src"]).split()
    assert connect_src.count(_HUB) == 1 and "https://hub.default.example.com" in connect_src
    # An origin and nothing else of the registration: every URL source (http, https, ws, wss) is a bare
    # origin, with no path, query, fragment or credential; keyword and scheme sources are not URLs.
    url_sources = [source for source in connect_src[1:] if "://" in source]
    assert url_sources
    assert all(re.fullmatch(r"[a-z]+://[^/@?#\s]+", source) for source in url_sources), url_sources
    assert _TOKEN not in anonymous
    assert str(platform_id) not in anonymous
