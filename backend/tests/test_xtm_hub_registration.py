"""XTM One's registration with the XTM Hub: the rules that need no database.

The Hub check (what is sent, how each answer and each failure reads), the
version and Hub URL the registration is bound to, the request body the API
validates (422 before anything is sent), and the status each answer leads to.
The database half is ``test_xtm_hub_registration_postgres.py``.
"""

from __future__ import annotations

import uuid

import pytest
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
    assert set(XtmHubRegistrationStatusResponse.model_fields) == {"status", "hub_url", "default_hub_url"}


class _HubWithoutTheField:
    """A Hub that does not validate the query naming ``organizationName``; it answers the legacy one."""

    def __init__(self, validation_err: str, legacy_status: str = "active"):
        self.validation_err, self.legacy_status, self.queries = validation_err, legacy_status, []

    async def __call__(self, base_url, query, variables, action, **credentials):
        self.queries.append(query)
        if "organizationName" in query:
            return None, self.validation_err
        return {"refreshPlatformRegistrationConnectivityStatus": {"status": self.legacy_status}}, None


_VALIDATION_REFUSAL = f"{hub._REFUSED} Hub error: GRAPHQL_VALIDATION_FAILED."


@pytest.mark.parametrize("legacy_status", ["active", "inactive", "not_found"])
@pytest.mark.asyncio
async def test_a_hub_that_does_not_know_the_organization_field_is_asked_the_legacy_query(monkeypatch, legacy_status):
    fake = _HubWithoutTheField(_VALIDATION_REFUSAL, legacy_status)
    monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")

    answer = await registration.check_registration("https://hub.example.com", _PLATFORM, _TOKEN, "CE")

    # The legacy query decides, as it always did; the Hub named no organization.
    assert answer == registration.HubAnswer(legacy_status)
    assert fake.queries == [registration.REFRESH_MUTATION_WITH_ORGANIZATION, registration.REFRESH_MUTATION]


@pytest.mark.parametrize(
    "err",
    [hub._REFUSED, f"{hub._REFUSED} Hub error: FORBIDDEN_ACCESS.", hub._NOT_A_HUB, hub._UNREACHABLE],
    ids=["refused", "other-code", "not-a-hub", "unreachable"],
)
@pytest.mark.asyncio
async def test_only_a_validation_refusal_falls_back_to_the_legacy_query(monkeypatch, err):
    fake = _HubWithoutTheField(err)
    monkeypatch.setattr(hub, "xtm_hub_graphql", fake)
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")

    answer = await registration.check_registration("https://hub.example.com", _PLATFORM, _TOKEN, "CE")

    assert fake.queries == [registration.REFRESH_MUTATION_WITH_ORGANIZATION]
    assert answer.result == ("unreachable" if err == hub._UNREACHABLE else "refused")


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
