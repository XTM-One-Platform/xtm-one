"""XTM One's registration with the XTM Hub: the rules that need no database.

The Hub check (what is sent, how each answer and each failure reads), the
version and Hub URL the registration is bound to, the request body the API
validates (422 before anything is sent), and the status each answer leads to.
The database half is ``test_xtm_hub_registration_postgres.py``.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api.v1.xtm_hub_registration import RegisterRequest, XtmHubRegistrationStatusResponse
from app.core import config
from app.core.config import settings
from app.integrations.providers import xtm_hub as hub
from app.models.xtm_hub_registration import (
    STATUS_LOST_CONNECTIVITY,
    STATUS_NEEDS_REREGISTRATION,
    STATUS_REGISTERED,
    XtmHubRegistration,
)
from app.services import xtm_hub_registration as registration

_PLATFORM = uuid.UUID("6a3c2a8e-1f2b-4c3d-9e8f-0a1b2c3d4e5f")
# Computed, so no literal looks like a credential to a secret scanner.
_TOKEN = str(uuid.uuid5(uuid.NAMESPACE_URL, "test:xtm-hub-platform-token"))


@pytest.mark.parametrize(
    ("app_version", "expected"),
    [
        ("1.260513.0", "1.260513.0"),
        ("1.260513.0-lts.1", "1.260513.0"),
        ("1.260513.0-dev.0123456", "1.260513.0"),
        ("0.0.0-dev", "0.0.0"),
        ("01.02.03", "1.2.3"),
        ("", "0.0.0"),
        ("not-a-version", "0.0.0"),
    ],
)
def test_the_registration_sends_the_version_core(monkeypatch, app_version, expected):
    monkeypatch.setattr(settings, "app_version", app_version)
    assert registration.registration_platform_version() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://hub.example.com/", "https://hub.example.com"),
        (None, hub.xtm_hub_default_url()),
        ("", hub.xtm_hub_default_url()),
        ("http://localhost:4002", "http://localhost:4002"),
        ("http://127.0.0.1:4002/", "http://127.0.0.1:4002"),
        ("http://[::1]:4002", "http://[::1]:4002"),
        ("http://hub.example.com", ""),
        ("http://10.0.0.5", ""),
        ("hub.example.com", ""),
        ("https://user:pw@hub.example.com", ""),
        ("ftp://hub.example.com", ""),
    ],
    ids=lambda v: repr(v),
)
def test_the_token_only_travels_over_https_or_to_this_machine(raw, expected):
    assert registration.registration_hub_url(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://hub.example.com/", "https://hub.example.com"),
        ("  https://staging.hub.example.com  ", "https://staging.hub.example.com"),
        ("http://localhost:4002", "http://localhost:4002"),
        ("", "https://hub.filigran.io"),
    ],
    ids=lambda v: repr(v),
)
def test_the_default_hub_url_is_read_from_the_environment(raw, expected):
    assert config.Settings(xtm_hub_default_url=raw).xtm_hub_default_url == expected


@pytest.mark.parametrize(
    "raw",
    ["hub.example.com", "ftp://hub.example.com", "https://user:pw@hub.example.com", "https://hub.example.com/?a=1"],
)
def test_a_malformed_default_hub_url_refuses_to_start(raw):
    with pytest.raises(ValidationError, match="XTM_HUB_DEFAULT_URL"):
        config.Settings(xtm_hub_default_url=raw)


def test_every_reader_of_the_default_hub_follows_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "xtm_hub_default_url", "https://staging.hub.example.com")

    assert hub.xtm_hub_default_url() == "https://staging.hub.example.com"
    assert hub.xtm_hub_base_url("") == "https://staging.hub.example.com"
    assert registration.registration_hub_url(None) == "https://staging.hub.example.com"
    assert XtmHubRegistrationStatusResponse(status="unregistered", hub_url=None).default_hub_url == (
        "https://staging.hub.example.com"
    )


class _Hub:
    def __init__(self, data=None, err=None):
        self.data, self.err, self.calls = data, err, []

    async def __call__(self, base_url, query, variables, action, **credentials):
        self.calls.append((base_url, query, variables, action))
        self.credentials = credentials
        return self.data, self.err


@pytest.mark.parametrize("contract", ["EE", "CE"])
@pytest.mark.asyncio
async def test_the_check_sends_this_platform_identity_its_token_and_its_contract(monkeypatch, contract):
    fake = _Hub(data={"refreshPlatformRegistrationConnectivityStatus": {"status": "active"}})
    monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
    monkeypatch.setattr(settings, "app_version", "1.260930.0-dev.abcdef1")
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")

    result = await registration.check_registration("https://hub.example.com", _PLATFORM, _TOKEN, contract)

    assert result == registration.HubAnswer("active")
    assert len(fake.calls) == 1
    base_url, query, variables, _action = fake.calls[0]
    assert base_url == "https://hub.example.com"
    assert query == registration.REFRESH_MUTATION_WITH_ORGANIZATION
    assert variables == {
        "input": {
            "platformId": str(_PLATFORM),
            "token": _TOKEN,
            "platformVersion": "1.260930.0",
            "platformIdentifier": "xtmone",
            "platformContract": contract,
        }
    }


@pytest.mark.parametrize(
    ("platform_mode", "expected_query"),
    [
        ("xtm_one", registration.REFRESH_MUTATION_WITH_ORGANIZATION),
        ("ai_disabled", registration.REFRESH_MUTATION_WITH_ORGANIZATION),
        ("copilot", registration.REFRESH_MUTATION),
    ],
)
@pytest.mark.asyncio
async def test_the_check_asks_for_the_organization_in_xtm_one_mode_only(monkeypatch, platform_mode, expected_query):
    fake = _Hub(data={"refreshPlatformRegistrationConnectivityStatus": {"status": "active"}})
    monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
    monkeypatch.setattr(settings, "platform_mode", platform_mode)

    await registration.check_registration("https://hub.example.com", _PLATFORM, _TOKEN, "CE")

    assert fake.calls[0][1] == expected_query
    assert ("organizationName" in expected_query) == settings.is_xtm_one


@pytest.mark.parametrize(("edition", "expected"), [("enterprise", "EE"), ("community", "CE")])
@pytest.mark.asyncio
async def test_the_contract_is_the_edition_the_platform_reports(monkeypatch, edition, expected):
    from app.api.v1 import platform

    async def deployment_edition(_db):
        return edition

    monkeypatch.setattr(platform, "get_deployment_edition", deployment_edition)
    assert await registration.registration_contract(object()) == expected


@pytest.mark.parametrize(
    ("data", "err", "expected"),
    [
        ({"refreshPlatformRegistrationConnectivityStatus": {"status": "inactive"}}, None, "inactive"),
        ({"refreshPlatformRegistrationConnectivityStatus": {"status": "not_found"}}, None, "not_found"),
        (None, hub._UNREACHABLE, "unreachable"),
        (None, hub._UNAVAILABLE, "unreachable"),
        (None, hub._NOT_A_HUB, "refused"),
        (None, hub._REFUSED, "refused"),
        ({"refreshPlatformRegistrationConnectivityStatus": {"status": "maybe"}}, None, "refused"),
        ({"refreshPlatformRegistrationConnectivityStatus": None}, None, "refused"),
        ({}, None, "refused"),
    ],
    ids=["inactive", "not-found", "unreachable", "unavailable", "not-a-hub", "graphql-error", "unknown-status", "null", "empty"],
)
@pytest.mark.asyncio
async def test_each_hub_answer_reads_as_one_check_result(monkeypatch, data, err, expected):
    monkeypatch.setattr(hub, "xtm_hub_graphql", _Hub(data=data, err=err))
    answer = await registration.check_registration("https://hub.example.com", _PLATFORM, _TOKEN, "CE")
    assert answer == registration.HubAnswer(expected)


@pytest.mark.parametrize(
    ("named", "expected"),
    [
        ("Filigran", "Filigran"),
        ("  Acme Corp  ", "Acme Corp"),
        ("x" * 300, "x" * 255),
        ("", None),
        ("   ", None),
        (None, None),
        (42, None),
    ],
    ids=["named", "trimmed", "bounded", "empty", "blank", "null", "not-a-string"],
)
@pytest.mark.asyncio
async def test_the_organization_the_hub_names_is_read_from_its_answer(monkeypatch, named, expected):
    data = {"refreshPlatformRegistrationConnectivityStatus": {"status": "active", "organizationName": named}}
    monkeypatch.setattr(hub, "xtm_hub_graphql", _Hub(data=data))
    answer = await registration.check_registration("https://hub.example.com", _PLATFORM, _TOKEN, "CE")
    assert answer == registration.HubAnswer("active", expected)


@pytest.mark.asyncio
async def test_an_answer_that_is_not_a_check_result_carries_no_organization(monkeypatch):
    data = {"refreshPlatformRegistrationConnectivityStatus": {"status": "maybe", "organizationName": "Acme"}}
    monkeypatch.setattr(hub, "xtm_hub_graphql", _Hub(data=data))
    answer = await registration.check_registration("https://hub.example.com", _PLATFORM, _TOKEN, "CE")
    assert answer == registration.HubAnswer("refused")


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ("active", STATUS_REGISTERED),
        ("inactive", STATUS_LOST_CONNECTIVITY),
        ("unreachable", STATUS_LOST_CONNECTIVITY),
        ("refused", STATUS_LOST_CONNECTIVITY),
        ("not_found", None),
    ],
)
def test_each_check_result_leads_to_one_status(result, expected):
    assert registration.status_after(result) == expected


def test_a_valid_registration_body_is_normalised():
    body = RegisterRequest(hub_url=" https://hub.example.com/ ", token=f" {_TOKEN.upper()} ")
    assert body.hub_url == "https://hub.example.com"
    assert body.token == _TOKEN


@pytest.mark.parametrize(
    ("hub_url", "token", "field"),
    [
        ("https://hub.example.com", "not-a-token", "token"),
        ("https://hub.example.com", "", "token"),
        ("https://hub.example.com", "x" * 65, "token"),
        ("http://hub.example.com", _TOKEN, "hub_url"),
        ("javascript:alert(1)", _TOKEN, "hub_url"),
        ("", _TOKEN, "hub_url"),
    ],
    ids=["not-a-uuid", "empty-token", "long-token", "plain-http", "script", "empty-url"],
)
def test_an_invalid_registration_body_is_refused_before_anything_is_sent(hub_url, token, field):
    with pytest.raises(ValidationError) as caught:
        RegisterRequest(hub_url=hub_url, token=token)
    assert [error["loc"][0] for error in caught.value.errors()] == [field]


@pytest.mark.parametrize(
    ("license_type", "validated", "expected"),
    [("trial", True, "trial"), ("standard", True, "standard"), ("trial", False, "CE")],
    ids=["trial", "other-type-as-is", "no-valid-licence"],
)
@pytest.mark.asyncio
async def test_an_automatic_registration_declares_the_licence_type_as_is(
    monkeypatch, license_type, validated, expected
):
    from types import SimpleNamespace

    from app.api.v1 import platform_settings_helpers
    from app.services import xtm_license

    async def platform_settings(_db):
        return None

    monkeypatch.setattr(platform_settings_helpers, "get_platform_settings", platform_settings)
    monkeypatch.setattr(
        xtm_license,
        "resolve_xtm_license",
        lambda _ps: SimpleNamespace(license_type=license_type, license_validated=validated),
    )
    assert await registration.auto_register_contract(object()) == expected


_WHO = uuid.UUID("0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d")


def _row(status: str) -> XtmHubRegistration:
    return XtmHubRegistration(
        hub_url="https://hub.example.com",
        platform_id=_PLATFORM,
        token_enc="not-served",
        status=status,
        registered_at=None,
        last_check_at=None,
        last_check_result=None,
        connected_by_id=_WHO,
        connected_by_name="Ada Admin",
        hub_organization_name="Acme Corp",
    )


@pytest.mark.parametrize(
    ("status", "connected", "reason"),
    [
        (STATUS_REGISTERED, True, None),
        (STATUS_LOST_CONNECTIVITY, False, "connectivity_lost"),
        (STATUS_NEEDS_REREGISTRATION, False, "platform_id_changed"),
    ],
)
def test_xtm_one_reads_who_connected_the_organization_and_why_it_is_not_connected(
    monkeypatch, status, connected, reason
):
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")

    view = registration.view_of(_row(status))

    assert (view.connected, view.not_connected_reason) == (connected, reason)
    assert (view.connected_by_id, view.connected_by_name, view.hub_organization_name) == (
        _WHO,
        "Ada Admin",
        "Acme Corp",
    )


def test_xtm_one_reports_an_unregistered_platform_as_not_connected(monkeypatch):
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    view = registration.view_of(None)
    assert (view.status, view.connected, view.not_connected_reason, view.hub_organization_name) == (
        "unregistered",
        False,
        None,
        None,
    )


@pytest.mark.parametrize("status", [STATUS_REGISTERED, STATUS_NEEDS_REREGISTRATION])
def test_copilot_mode_never_reads_the_new_columns(monkeypatch, status):
    monkeypatch.setattr(settings, "platform_mode", "copilot")

    for view in (registration.view_of(_row(status)), registration.view_of(None)):
        assert (
            view.connected,
            view.not_connected_reason,
            view.connected_by_id,
            view.connected_by_name,
            view.hub_organization_name,
        ) == (None, None, None, None, None)


def test_the_member_wide_status_never_carries_who_connected_or_the_organization():
    assert set(XtmHubRegistrationStatusResponse.model_fields) == {"status", "hub_url", "default_hub_url", "hub_reachable"}


@pytest.mark.parametrize(
    ("full_name", "email", "expected"),
    [
        ("Ada Admin", "ada@acme.one.test", "Ada Admin"),
        ("  Ada Admin  ", "ada@acme.one.test", "Ada Admin"),
        ("", "ada@acme.one.test", "ada@acme.one.test"),
        ("   ", "ada@acme.one.test", "ada@acme.one.test"),
        ("x" * 300, "ada@acme.one.test", "x" * 255),
        ("", "", None),
    ],
    ids=["name", "trimmed", "no-name", "blank-name", "bounded", "nothing"],
)
def test_who_connected_is_the_full_name_else_the_email(full_name, email, expected):
    from app.models.user import User

    assert registration._connected_by_name(User(full_name=full_name, email=email)) == expected


# ---------------------------------------------------------------------------
# XTM_HUB_API_URL: the address the backend reaches the Hub on, and the
# reachability probe (HEAD /health) the status serves.
# ---------------------------------------------------------------------------

_PUBLIC = "https://hub.example.com"
# A distinctive host, so a leak of the override anywhere is a plain substring match.
_OVERRIDE = "https://override-marker.internal.example.com"
_REFUSED_OVERRIDES = ["http://override-marker.internal.example.com", "https://user:pw@override-marker.example.com"]


@pytest.fixture(autouse=True)
def _fresh_reachability(monkeypatch):
    # XTM One mode unless a test says Copilot: the probe is behind the mode check.
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    registration.forget_reachability()
    yield
    registration.forget_reachability()


def _app_logs(caplog) -> str:
    """What the application logged: httpx's own request line is demoted to WARNING by ``core/logging.py``."""
    return "\n".join(
        record.getMessage() for record in caplog.records if record.name.split(".")[0] not in ("httpx", "httpcore")
    )


class _Probe:
    """Routes the provider's egress client to a ``MockTransport`` and records what was sent."""

    def __init__(self, monkeypatch, handler):
        self.requests: list[httpx.Request] = []
        self.client_kwargs: list[dict] = []
        real_client = hub.egress_client

        async def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            result = handler(request)
            if asyncio.iscoroutine(result):
                result = await result
            return result

        def factory(**kwargs):
            self.client_kwargs.append(dict(kwargs))
            return real_client(transport=httpx.MockTransport(respond), **kwargs)

        monkeypatch.setattr(hub, "egress_client", factory)


def _up(_request):
    return httpx.Response(200)


@pytest.mark.parametrize(
    ("override", "hub_url", "expected"),
    [
        ("", _PUBLIC + "/", _PUBLIC),
        ("   ", _PUBLIC, _PUBLIC),
        ("", None, "https://hub.filigran.io"),
        (_OVERRIDE + "/", _PUBLIC, _OVERRIDE),
        ("http://localhost:4002", _PUBLIC, "http://localhost:4002"),
        (_REFUSED_OVERRIDES[0], _PUBLIC, ""),
        (_REFUSED_OVERRIDES[1], _PUBLIC, ""),
        ("override-marker.internal.example.com", _PUBLIC, ""),
    ],
    ids=["unset", "blank", "unset-default-hub", "override", "override-on-this-machine", "plain-http", "credentials", "no-scheme"],
)
def test_the_server_url_is_the_override_else_the_hub_url_and_always_passes_the_guard(
    monkeypatch, override, hub_url, expected
):
    monkeypatch.setattr(settings, "xtm_hub_api_url", override)
    assert hub.xtm_hub_server_url(hub_url) == expected


@pytest.mark.asyncio
async def test_the_check_goes_to_the_override_and_the_registration_keeps_the_public_url(monkeypatch):
    monkeypatch.setattr(settings, "xtm_hub_api_url", _OVERRIDE)
    fake = _Hub(data={"refreshPlatformRegistrationConnectivityStatus": {"status": "active"}})
    monkeypatch.setattr(hub, "xtm_hub_graphql", fake)

    assert (await registration.check_registration(_PUBLIC, _PLATFORM, _TOKEN, "CE")).result == "active"

    assert [call[0] for call in fake.calls] == [_OVERRIDE]


@pytest.mark.parametrize("override", _REFUSED_OVERRIDES)
@pytest.mark.asyncio
async def test_an_override_the_guard_refuses_is_never_called_does_not_fall_back_and_reads_unreachable(monkeypatch, caplog, override):
    monkeypatch.setattr(settings, "xtm_hub_api_url", override)
    fake = _Hub(data={"refreshPlatformRegistrationConnectivityStatus": {"status": "active"}})
    monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
    probe = _Probe(monkeypatch, _up)

    with caplog.at_level("DEBUG"):
        assert (await registration.check_registration(_PUBLIC, _PLATFORM, _TOKEN, "CE")).result == "unreachable"
        assert await registration.hub_reachable(_PUBLIC) is False

    assert fake.calls == []
    assert probe.requests == []
    assert "override-marker" not in _app_logs(caplog)


@pytest.mark.asyncio
async def test_the_probe_sends_a_head_on_health_without_redirects_proxy_or_credentials(monkeypatch):
    probe = _Probe(monkeypatch, _up)

    assert await hub.xtm_hub_is_reachable(_PUBLIC) is True

    (request,) = probe.requests
    assert (request.method, str(request.url)) == ("HEAD", f"{_PUBLIC}/health")
    assert "authorization" not in request.headers and "xtm-hub-platform-token" not in request.headers
    assert probe.client_kwargs == [{"timeout": 3, "trust_env": False, "follow_redirects": False}]


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (lambda request: httpx.Response(200), True),
        (lambda request: httpx.Response(204), True),
        (lambda request: httpx.Response(503), False),
        (lambda request: httpx.Response(404), False),
        (lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example.com/health"}), False),
    ],
    ids=["ok", "no-content", "unavailable", "not-found", "redirect-not-followed"],
)
@pytest.mark.asyncio
async def test_a_hub_answering_2xx_is_reachable(monkeypatch, handler, expected):
    probe = _Probe(monkeypatch, handler)
    assert await hub.xtm_hub_is_reachable(_PUBLIC) is expected
    assert len(probe.requests) == 1


@pytest.mark.asyncio
async def test_an_unreachable_hub_is_reported_unreachable(monkeypatch, caplog):
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    _Probe(monkeypatch, refuse)
    with caplog.at_level("DEBUG"):
        assert await hub.xtm_hub_is_reachable(_OVERRIDE) is False
    assert "override-marker" not in _app_logs(caplog)


@pytest.mark.asyncio
async def test_a_failed_probe_is_said_once_without_the_address(monkeypatch, caplog):
    _Probe(monkeypatch, lambda _request: httpx.Response(503))

    with caplog.at_level("DEBUG"):
        answers = [await hub.xtm_hub_is_reachable(_OVERRIDE) for _ in range(5)]

    assert answers == [False] * 5
    said = [record for record in caplog.records if "check reachability failed" in record.getMessage()]
    assert len(said) == 1
    assert "override-marker" not in _app_logs(caplog)


@pytest.mark.asyncio
async def test_a_hub_too_slow_is_unreachable_within_the_short_timeout(monkeypatch):
    monkeypatch.setattr(hub, "_HEALTH_TIMEOUT_SECONDS", 0.05)

    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200)

    _Probe(monkeypatch, slow)
    started = time.monotonic()
    assert await hub.xtm_hub_is_reachable(_PUBLIC) is False
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_the_probe_goes_to_the_override_when_set_and_to_the_hub_url_otherwise(monkeypatch):
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    probe = _Probe(monkeypatch, _up)

    monkeypatch.setattr(settings, "xtm_hub_api_url", "")
    assert await registration.hub_reachable(_PUBLIC) is True
    monkeypatch.setattr(settings, "xtm_hub_api_url", _OVERRIDE)
    assert await registration.hub_reachable(_PUBLIC) is True

    assert [str(request.url) for request in probe.requests] == [f"{_PUBLIC}/health", f"{_OVERRIDE}/health"]


@pytest.mark.parametrize("mode", ["copilot", "dev"])
@pytest.mark.asyncio
async def test_in_copilot_mode_no_health_check_is_ever_sent(monkeypatch, mode):
    monkeypatch.setattr(settings, "platform_mode", mode)
    probe = _Probe(monkeypatch, _up)

    assert await registration.hub_reachable(_PUBLIC) is None
    assert await registration.hub_reachable(None) is None

    assert probe.requests == []


@pytest.mark.asyncio
async def test_an_answer_is_reused_briefly_then_asked_again(monkeypatch):
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    probe = _Probe(monkeypatch, _up)

    assert await registration.hub_reachable(_PUBLIC) is True
    assert await registration.hub_reachable(_PUBLIC) is True
    assert len(probe.requests) == 1

    monkeypatch.setattr(registration, "REACHABILITY_TTL_SECONDS", 0)
    assert await registration.hub_reachable(_PUBLIC) is True
    assert len(probe.requests) == 2


_STORED_HUB = "https://stored-hub.example.com"


class _FakeDb:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


def _stored_registration(status="registered", hub_url=_STORED_HUB):
    return SimpleNamespace(
        status=status,
        hub_url=hub_url,
        registered_at=None,
        last_check_at=None,
        last_check_result="active",
        connected_by_name=None,
        connected_by_id=None,
        hub_organization_name=None,
    )


@asynccontextmanager
async def _routes_client(monkeypatch, *, stored=None, admin=False, db=None):
    """The registration routes with no database: ``stored`` is the registration the service loads."""
    from fastapi import FastAPI

    from app.api import deps
    from app.api.v1 import xtm_hub_registration as routes
    from app.core.database import get_db

    async def load(_db):
        return stored

    async def platform_id(_db):
        return _PLATFORM

    monkeypatch.setattr(registration, "load_registration", load)
    monkeypatch.setattr(registration, "current_platform_id", platform_id)
    application = FastAPI()
    application.include_router(routes.router, prefix="/api/v1/xtm-hub")
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=admin, role="admin" if admin else "user", email="a@acme.one.test")
    application.dependency_overrides[deps.get_current_user] = lambda: user
    application.dependency_overrides[get_db] = lambda: db if db is not None else _FakeDb()
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        yield client


@pytest.mark.parametrize(
    ("handler", "expected"),
    [(_up, True), (lambda request: httpx.Response(503), False)],
    ids=["up", "down"],
)
@pytest.mark.asyncio
async def test_the_status_response_says_whether_the_hub_is_reachable_and_never_the_override(
    monkeypatch, caplog, handler, expected
):
    monkeypatch.setattr(settings, "xtm_hub_api_url", _OVERRIDE)
    _Probe(monkeypatch, handler)

    with caplog.at_level("DEBUG"):
        async with _routes_client(monkeypatch) as client:
            response = await client.get("/api/v1/xtm-hub/registration/status")

    assert response.status_code == 200
    assert response.json() == {
        "status": "unregistered",
        "hub_url": None,
        "default_hub_url": hub.xtm_hub_default_url(),
        "hub_reachable": expected,
    }
    assert "override-marker" not in response.text
    assert "override-marker" not in _app_logs(caplog)


@pytest.mark.asyncio
async def test_the_status_of_a_registration_probes_its_stored_hub_url(monkeypatch):
    probe = _Probe(monkeypatch, _up)

    async with _routes_client(monkeypatch, stored=_stored_registration()) as client:
        response = await client.get("/api/v1/xtm-hub/registration/status")

    assert response.json() == {
        "status": "registered",
        "hub_url": _STORED_HUB,
        "default_hub_url": hub.xtm_hub_default_url(),
        "hub_reachable": True,
    }
    assert [str(request.url) for request in probe.requests] == [f"{_STORED_HUB}/health"]


@pytest.mark.asyncio
async def test_the_status_frees_its_database_connection_before_the_hub_is_asked(monkeypatch):
    db = _FakeDb()
    commits_when_asked: list[int] = []

    def handler(_request):
        commits_when_asked.append(db.commits)
        return httpx.Response(200)

    _Probe(monkeypatch, handler)

    async with _routes_client(monkeypatch, db=db) as client:
        response = await client.get("/api/v1/xtm-hub/registration/status")

    assert response.status_code == 200
    assert commits_when_asked == [1]


@pytest.mark.asyncio
async def test_the_status_serves_no_reachability_in_copilot_mode(monkeypatch):
    monkeypatch.setattr(settings, "platform_mode", "copilot")
    probe = _Probe(monkeypatch, _up)

    async with _routes_client(monkeypatch) as client:
        response = await client.get("/api/v1/xtm-hub/registration/status")

    assert response.json()["hub_reachable"] is None
    assert probe.requests == []


@pytest.mark.asyncio
async def test_a_down_answer_is_reused_for_the_ttl_like_an_up_one(monkeypatch):
    probe = _Probe(monkeypatch, lambda request: httpx.Response(503))

    assert [await registration.hub_reachable(_PUBLIC) for _ in range(3)] == [False, False, False]

    assert len(probe.requests) == 1


@pytest.mark.asyncio
async def test_the_kept_answer_is_per_address(monkeypatch):
    probe = _Probe(
        monkeypatch,
        lambda request: httpx.Response(503 if request.url.host == "down.example.com" else 200),
    )

    assert await registration.hub_reachable("https://up.example.com") is True
    assert await registration.hub_reachable("https://down.example.com") is False
    assert await registration.hub_reachable("https://up.example.com") is True
    assert await registration.hub_reachable("https://down.example.com") is False

    assert [request.url.host for request in probe.requests] == ["up.example.com", "down.example.com"]


@pytest.mark.asyncio
async def test_concurrent_reads_share_one_probe(monkeypatch):
    async def slow(request):
        await asyncio.sleep(0.05)
        return httpx.Response(503)

    probe = _Probe(monkeypatch, slow)

    answers = await asyncio.gather(*(registration.hub_reachable(_PUBLIC) for _ in range(8)))

    assert answers == [False] * 8
    assert len(probe.requests) == 1
    assert registration._probing == {}


@pytest.mark.asyncio
async def test_forgetting_an_address_makes_the_next_read_ask_again(monkeypatch):
    probe = _Probe(monkeypatch, _up)

    await registration.hub_reachable(_PUBLIC)
    registration.forget_reachability(hub.xtm_hub_server_url(_PUBLIC))
    await registration.hub_reachable(_PUBLIC)

    assert len(probe.requests) == 2


@pytest.mark.asyncio
async def test_a_check_now_drops_the_kept_answer_of_its_hub(monkeypatch):
    probe = _Probe(monkeypatch, _up)
    stored = _stored_registration()
    stored.generation, stored.platform_id, stored.token_enc = 1, _PLATFORM, "ciphertext"

    class Db(_FakeDb):
        async def get(self, *_args, **_kwargs):
            return stored

    async def load(_db):
        return stored

    async def platform_id(_db):
        return _PLATFORM

    async def contract(_db):
        return "CE"

    async def outcome(*_args):
        return "active"

    async def applied(*_args):
        return True, "registered"

    monkeypatch.setattr(registration, "load_registration", load)
    monkeypatch.setattr(registration, "current_platform_id", platform_id)
    monkeypatch.setattr(registration, "registration_contract", contract)
    monkeypatch.setattr(registration, "_check_snapshot", outcome)
    monkeypatch.setattr(registration, "_apply", applied)
    assert await registration.hub_reachable(_STORED_HUB) is True

    await registration.check_now(Db())

    assert await registration.hub_reachable(_STORED_HUB) is True
    assert len(probe.requests) == 2


@pytest.mark.asyncio
async def test_a_check_now_on_an_unregistered_platform_drops_the_kept_answer(monkeypatch):
    probe = _Probe(monkeypatch, _up)

    async def load(_db):
        return None

    monkeypatch.setattr(registration, "load_registration", load)
    assert await registration.hub_reachable(None) is True

    assert await registration.check_now(_FakeDb()) == registration.UNREGISTERED

    assert await registration.hub_reachable(None) is True
    assert len(probe.requests) == 2


@pytest.mark.parametrize(("mode", "asked"), [("xtm_one", 1), ("copilot", 0), ("dev", 0)])
@pytest.mark.asyncio
async def test_the_check_endpoint_asks_the_hub_in_xtm_one_mode_only(monkeypatch, mode, asked):
    monkeypatch.setattr(settings, "platform_mode", mode)
    calls = []
    after = registration.view_of(_stored_registration("registered"))

    async def check_now(_db):
        calls.append(1)
        return after

    monkeypatch.setattr(registration, "check_now", check_now)
    probe = _Probe(monkeypatch, _up)

    async with _routes_client(monkeypatch, stored=_stored_registration("registered"), admin=True) as client:
        response = await client.post("/api/v1/xtm-hub/registration/check")

    assert response.status_code == 200
    assert len(calls) == asked
    assert probe.requests == []
    # The answer is the stored registration, as it is (no transition to audit either way).
    assert response.json()["status"] == "registered"


@pytest.mark.asyncio
async def test_the_check_endpoint_stays_admin_only_in_copilot_mode(monkeypatch):
    monkeypatch.setattr(settings, "platform_mode", "copilot")

    async with _routes_client(monkeypatch, stored=_stored_registration(), admin=False) as client:
        response = await client.post("/api/v1/xtm-hub/registration/check")

    assert response.status_code == 403


def test_a_refused_api_url_is_said_once_without_its_value(monkeypatch, caplog):
    monkeypatch.setattr(settings, "xtm_hub_api_url", _REFUSED_OVERRIDES[0])

    with caplog.at_level("DEBUG"):
        assert [hub.xtm_hub_server_url(_PUBLIC) for _ in range(5)] == [""] * 5

    said = [record for record in caplog.records if "XTM_HUB_API_URL" in record.getMessage()]
    assert len(said) == 1
    assert "override-marker" not in _app_logs(caplog)


class _AutoHub:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, base_url, query, variables, action, **credentials):
        self.calls.append((base_url, credentials))
        return {"autoRegisterPlatform": {"success": True}}, None


def _auto_register_without_database(monkeypatch, fake):
    stored = {}

    async def platform_id(_db):
        return _PLATFORM

    async def users(_db):
        return 0

    async def contract(_db):
        return "trial"

    async def store(_db, *, hub_url, platform_id, token, connected_by=None, organization_name=None):
        stored["hub_url"] = hub_url
        return SimpleNamespace(hub_url=hub_url)

    monkeypatch.setattr(registration, "current_platform_id", platform_id)
    monkeypatch.setattr(registration, "existing_users_count", users)
    monkeypatch.setattr(registration, "auto_register_contract", contract)
    monkeypatch.setattr(registration, "_store_registration", store)
    monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
    monkeypatch.setattr(settings, "xtm_hub_default_url", _PUBLIC)
    return stored


@pytest.mark.asyncio
async def test_an_automatic_registration_calls_the_override_and_stores_the_public_url(monkeypatch):
    monkeypatch.setattr(settings, "xtm_hub_api_url", _OVERRIDE)
    fake = _AutoHub()
    stored = _auto_register_without_database(monkeypatch, fake)

    await registration.auto_register(object(), token=_TOKEN)

    assert [call[0] for call in fake.calls] == [_OVERRIDE]
    assert stored == {"hub_url": _PUBLIC}


@pytest.mark.parametrize("override", _REFUSED_OVERRIDES)
@pytest.mark.asyncio
async def test_an_automatic_registration_never_calls_an_override_the_guard_refuses(monkeypatch, override):
    monkeypatch.setattr(settings, "xtm_hub_api_url", override)
    fake = _AutoHub()
    stored = _auto_register_without_database(monkeypatch, fake)

    with pytest.raises(registration.RegistrationRefusedError) as refused:
        await registration.auto_register(object(), token=_TOKEN)

    assert fake.calls == [] and stored == {}
    assert "override-marker" not in str(refused.value)


@pytest.mark.asyncio
async def test_the_token_is_verified_on_the_override_and_bound_to_the_public_url(monkeypatch):
    monkeypatch.setattr(settings, "xtm_hub_api_url", _OVERRIDE)
    fake = _Hub(data={"refreshPlatformRegistrationConnectivityStatus": {"status": "active"}})
    stored = _auto_register_without_database(monkeypatch, fake)

    async def contract(_db):
        return "CE"

    monkeypatch.setattr(registration, "registration_contract", contract)

    await registration.register(object(), hub_url=_PUBLIC, token=_TOKEN)

    assert [call[0] for call in fake.calls] == [_OVERRIDE]
    assert stored == {"hub_url": _PUBLIC}


# ---------------------------------------------------------------------------
# The Hub origin the SPA document may connect to follows the registration:
# refreshed only where the registered Hub's origin can change, after the commit.
# ---------------------------------------------------------------------------


class _Events:
    """The order of the commits and of the refreshes the routes make."""

    def __init__(self, monkeypatch):
        self.log: list[str] = []
        from app.api.v1 import xtm_hub_registration as routes

        async def refresh():
            self.log.append("refresh")
            return ()

        async def audit(*_args, **_kwargs):
            self.log.append("audit")

        monkeypatch.setattr(routes, "refresh_xtm_hub_connect_origins", refresh)
        monkeypatch.setattr(routes, "log_audit", audit)

    def db(self):
        log = self.log

        class Db(_FakeDb):
            async def commit(self):
                log.append("commit")

        return Db()


@pytest.mark.asyncio
async def test_a_registration_refreshes_the_hub_origin_after_its_commit(monkeypatch):
    events = _Events(monkeypatch)

    async def store(_db, *, hub_url, token, connected_by=None):
        return SimpleNamespace(hub_url=hub_url)

    monkeypatch.setattr(registration, "register", store)
    async with _routes_client(monkeypatch, admin=True, db=events.db()) as client:
        response = await client.post(
            "/api/v1/xtm-hub/registration", json={"hub_url": "https://hub.example.com", "token": _TOKEN}
        )

    assert response.status_code == 200
    assert events.log.index("refresh") > events.log.index("commit")
    assert events.log.count("refresh") == 1


@pytest.mark.asyncio
async def test_an_automatic_registration_refreshes_the_hub_origin_after_its_commit(monkeypatch):
    events = _Events(monkeypatch)

    async def auto(_db, *, token):
        return SimpleNamespace(hub_url="https://hub.example.com")

    monkeypatch.setattr(registration, "auto_register", auto)
    async with _routes_client(monkeypatch, admin=True, db=events.db()) as client:
        response = await client.put("/api/v1/xtm-hub/registration/auto", json={"token": _TOKEN})

    assert response.status_code == 204
    assert events.log.index("refresh") > events.log.index("commit")
    assert events.log.count("refresh") == 1


@pytest.mark.asyncio
async def test_a_refused_registration_leaves_the_hub_origin_alone(monkeypatch):
    events = _Events(monkeypatch)

    async def refuse(_db, *, hub_url, token, connected_by=None):
        raise registration.RegistrationRefusedError("The XTM Hub could not be reached. Retry shortly.")

    monkeypatch.setattr(registration, "register", refuse)
    async with _routes_client(monkeypatch, admin=True, db=events.db()) as client:
        response = await client.post(
            "/api/v1/xtm-hub/registration", json={"hub_url": "https://hub.example.com", "token": _TOKEN}
        )

    assert response.status_code == 400
    assert "refresh" not in events.log


@pytest.mark.parametrize("had_one", [True, False])
@pytest.mark.asyncio
async def test_forgetting_the_registration_refreshes_the_hub_origin_after_its_commit(monkeypatch, had_one):
    events = _Events(monkeypatch)

    async def forget(_db):
        return had_one

    monkeypatch.setattr(registration, "forget", forget)
    async with _routes_client(monkeypatch, admin=True, db=events.db()) as client:
        response = await client.delete("/api/v1/xtm-hub/registration")

    assert response.status_code == 200
    assert events.log.index("refresh") > events.log.index("commit")


@pytest.mark.parametrize(
    ("before", "after", "refreshed"),
    [
        ("registered", "registered", False),
        ("registered", "lost_connectivity", False),
        ("lost_connectivity", "registered", False),
        ("registered", "needs_reregistration", False),
        ("unregistered", "unregistered", False),
        ("registered", "unregistered", True),
        ("lost_connectivity", "unregistered", True),
    ],
)
@pytest.mark.asyncio
async def test_a_check_refreshes_the_hub_origin_only_when_it_deleted_the_registration(
    monkeypatch, before, after, refreshed
):
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    events = _Events(monkeypatch)
    stored = None if before == "unregistered" else _stored_registration(before)

    async def check_now(_db):
        return registration.view_of(None if after == "unregistered" else _stored_registration(after))

    monkeypatch.setattr(registration, "check_now", check_now)
    async with _routes_client(monkeypatch, stored=stored, admin=True, db=events.db()) as client:
        response = await client.post("/api/v1/xtm-hub/registration/check")

    assert response.status_code == 200
    assert ("refresh" in events.log) is refreshed
    if refreshed:
        assert events.log.index("refresh") > events.log.index("commit")


@pytest.mark.parametrize(
    ("new_status", "refreshed"),
    [("registered", False), ("lost_connectivity", False), ("needs_reregistration", False), (None, True)],
)
@pytest.mark.asyncio
async def test_a_heartbeat_refreshes_the_hub_origin_only_when_it_deleted_the_registration(
    monkeypatch, new_status, refreshed
):
    log: list[str] = []
    row = SimpleNamespace(
        generation=1, hub_url=_STORED_HUB, platform_id=_PLATFORM, token_enc="ciphertext", status="registered"
    )

    class Db:
        async def rollback(self):
            log.append("rollback")

        async def commit(self):
            log.append("commit")

    @asynccontextmanager
    async def session():
        yield Db()

    async def load(_db):
        return row

    async def platform_id(_db):
        return _PLATFORM

    async def contract(_db):
        return "CE"

    async def answer(*_args):
        return registration.HubAnswer("active")

    async def applied(*_args):
        return True, new_status

    async def audit(*_args):
        log.append("audit")

    async def refresh():
        log.append("refresh")
        return ()

    monkeypatch.setattr(registration, "async_session", session)
    monkeypatch.setattr(registration, "load_registration", load)
    monkeypatch.setattr(registration, "current_platform_id", platform_id)
    monkeypatch.setattr(registration, "registration_contract", contract)
    monkeypatch.setattr(registration, "_check_snapshot", answer)
    monkeypatch.setattr(registration, "_apply", applied)
    monkeypatch.setattr(registration, "_audit_transition", audit)
    monkeypatch.setattr(registration, "refresh_xtm_hub_connect_origins", refresh)

    assert await registration.heartbeat() == new_status

    assert ("refresh" in log) is refreshed
    if refreshed:
        assert log.index("refresh") > log.index("commit")
