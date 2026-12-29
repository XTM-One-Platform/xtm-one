# SPDX-License-Identifier: Apache-2.0

"""#5072: a service-side run on a platform-managed module re-mints its run-as JWT instead of failing after 10 minutes.

Organization syncs, findings destinations and CTEM collectors resolve the token once with ``_get_token``. Their
headers now carry the platform JWT re-minter, as the agent tools do, and an auth failure that survives it never tells
a service user to re-authorize an integration it cannot re-authorize.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import true

from app.integrations import http as http_mod
from app.services import integration_tools

_AUTH_REQUIRED = {"errors": [{"message": "You must be logged in to do this.", "extensions": {"code": "AUTH_REQUIRED"}}]}
_REAUTHORIZE = "re-authorize this integration"


class _Response:
    status_code = 200

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body

    def json(self) -> dict[str, Any]:
        return self._body


class _Rows:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalars(self) -> _Rows:
        return self

    def first(self) -> Any:
        return self._row


class _Db:
    """The session the connection builders read the company-managed integration from."""

    def __init__(self, integration: Any) -> None:
        self._integration = integration

    async def execute(self, *_a: Any, **_k: Any) -> _Rows:
        return _Rows(self._integration)


def _integration(auth_type: str = "platform_managed") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), auth_type=auth_type, is_company_managed=True)


def _platform(monkeypatch: pytest.MonkeyPatch, provider: str, token: str, minted: list[str], fresh: str) -> None:
    """A registered *provider* whose ``_get_token`` answers *token* and whose re-minter answers *fresh*."""

    async def _get_token(db: Any, integration_id: str, prov: str, **kw: Any) -> str:
        return f"https://{prov}.example||{token}"

    def _refresh_fn(integration_id: str, user_id: str | None) -> Any:
        async def _mint() -> str:
            minted.append(user_id or "")
            return fresh

        setattr(_mint, http_mod.PLATFORM_JWT_MINTER_ATTR, True)
        return _mint

    async def _visible(db: Any, user_id: Any) -> Any:
        return true()

    async def _registered(db: Any, provider: str) -> bool:
        return True

    monkeypatch.setattr("app.services.integration_tools._get_token", _get_token)
    monkeypatch.setattr("app.services.integration_tools._make_platform_jwt_refresh_fn", _refresh_fn)
    monkeypatch.setattr("app.api.v1.helpers.integration_visible_filter", _visible)
    monkeypatch.setattr("app.services.module_identity.platform_is_registered", _registered)
    monkeypatch.setattr("app.services.module_identity.service_account_refusal", lambda *a, **k: None)


def _opencti_answers(monkeypatch: pytest.MonkeyPatch, accepted: set[str], *, expire_after: int) -> list[str]:
    """OpenCTI accepts a bearer in *accepted*; the first token is refused after *expire_after* calls."""
    sent: list[str] = []

    async def _safe_request(client: Any, method: str, url: str, *a: Any, headers: Any, **kw: Any) -> Any:
        auth = headers["Authorization"]
        sent.append(auth)
        if auth in accepted and (auth != "Bearer first-token" or len(sent) <= expire_after):
            return _Response({"data": {"bundle": "ok"}}), None
        return _Response(_AUTH_REQUIRED), None

    monkeypatch.setattr("app.integrations.providers.opencti._common.safe_request", _safe_request)
    return sent


# -- (a) a run longer than the token lifetime keeps pushing ---------------------------------------------------------


@pytest.mark.asyncio
async def test_an_opencti_run_whose_token_expires_mid_run_remints_once_and_pushes_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.organization.opencti import opencti_gql

    minted: list[str] = []
    _platform(monkeypatch, "opencti", "first-token", minted, "fresh-token")
    sent = _opencti_answers(monkeypatch, {"Bearer first-token", "Bearer fresh-token"}, expire_after=3)
    gql = await opencti_gql(_Db(_integration()), "svc-user")
    assert not isinstance(gql, str)
    pushed = 0
    for _bundle in range(6):
        data, err = await gql("mutation XtmStixBundlePush { bundle }")
        assert err is None, err
        pushed += bool(data)
    assert pushed == 6
    assert minted == ["svc-user"]
    # Three bundles on the first token, one refused, then the fresh token for the rest of the run.
    assert sent[:4] == ["Bearer first-token"] * 4
    assert sent[4:] == ["Bearer fresh-token"] * 3


# -- (b) every service-side path carries the re-minter --------------------------------------------------------------


@pytest.mark.asyncio
async def test_opencti_gql_headers_carry_the_reminter(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.organization.opencti import opencti_gql

    _platform(monkeypatch, "opencti", "first-token", [], "fresh-token")
    sent = _opencti_answers(monkeypatch, {"Bearer fresh-token"}, expire_after=0)
    gql = await opencti_gql(_Db(_integration()), "svc-user")
    assert not isinstance(gql, str)
    _, err = await gql("query Me { me { id } }")
    assert err is None and sent == ["Bearer first-token", "Bearer fresh-token"]


@pytest.mark.asyncio
async def test_opencrq_connection_headers_carry_the_reminter(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection

    minted: list[str] = []
    _platform(monkeypatch, "opencrq", "first-token", minted, "fresh-token")
    connection = await _opencrq_connection(_Db(_integration()), "svc-user")
    assert not isinstance(connection, str)
    base_url, headers = connection
    assert base_url == "https://opencrq.example"
    assert headers.refresh_fn is not None and http_mod.mints_platform_jwt(headers)
    assert await headers.refresh_fn() == "fresh-token" and minted == ["svc-user"]


@pytest.mark.asyncio
async def test_ctem_user_creds_headers_carry_the_reminter(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.core.product_credentials import user_creds

    minted: list[str] = []
    _platform(monkeypatch, "openaev", "first-token", minted, "fresh-token")
    monkeypatch.setattr("app.services.ctem.core.product_credentials._get_token", integration_tools._get_token)
    creds = await user_creds(_Db(_integration()), "svc-user", "openaev", release=False)
    assert creds is not None
    base_url, headers = creds
    assert base_url == "https://openaev.example" and headers["Authorization"] == "Bearer first-token"
    assert headers.refresh_fn is not None and http_mod.mints_platform_jwt(headers)
    assert await headers.refresh_fn() == "fresh-token" and minted == ["svc-user"]


@pytest.mark.asyncio
async def test_a_static_key_integration_keeps_plain_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.core.product_credentials import user_creds
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection

    minted: list[str] = []
    _platform(monkeypatch, "openaev", "static-key", minted, "never")
    monkeypatch.setattr("app.services.ctem.core.product_credentials._get_token", integration_tools._get_token)
    creds = await user_creds(_Db(_integration("api_key")), "svc-user", "openaev", release=False)
    assert creds is not None and getattr(creds[1], "refresh_fn", None) is None
    connection = await _opencrq_connection(_Db(_integration("api_key")), "svc-user")
    assert not isinstance(connection, str) and connection[1].refresh_fn is None
    assert minted == []


# -- (c) an auth failure on a platform-managed path never says "re-authorize" ---------------------------------------


@pytest.mark.asyncio
async def test_an_opencti_token_refused_after_the_remint_names_no_reauthorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.organization.opencti import opencti_gql

    _platform(monkeypatch, "opencti", "first-token", [], "fresh-token")
    _opencti_answers(monkeypatch, set(), expire_after=0)
    gql = await opencti_gql(_Db(_integration()), "svc-user")
    assert not isinstance(gql, str)
    _, err = await gql("mutation XtmStixBundlePush { bundle }")
    assert err
    assert _REAUTHORIZE not in err


class _Refusing:
    """A client whose every request is answered 401, carrying the platform re-minter."""

    def __init__(self, refresh_fn: Any) -> None:
        self._refresh_fn = refresh_fn

    async def request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        return httpx.Response(401, request=httpx.Request(method, url))


@pytest.mark.asyncio
async def test_a_401_from_a_platform_managed_module_names_the_real_cause() -> None:
    async def _mint() -> str:
        return "fresh"

    setattr(_mint, http_mod.PLATFORM_JWT_MINTER_ATTR, True)
    _, err = await http_mod.safe_request(_Refusing(_mint), "get", "https://opencrq.example/trpc/x", "OpenCRQ", "read")
    assert err and _REAUTHORIZE not in err and "Nobody has to re-authorize" in err

    async def _oauth() -> str:
        return "fresh"

    _, err = await http_mod.safe_request(_Refusing(_oauth), "get", "https://example/x", "Example", "read")
    assert err and _REAUTHORIZE in err


def test_the_platform_reminter_is_marked() -> None:
    refresh = integration_tools.platform_refresh_fn(_integration(), "svc-user")
    assert refresh is not None and http_mod.mints_platform_jwt(SimpleNamespace(refresh_fn=refresh))
    assert integration_tools.platform_refresh_fn(_integration("api_key"), "svc-user") is None
