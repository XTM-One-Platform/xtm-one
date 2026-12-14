"""The ``{PROVIDER}_API_URL`` overrides; the former OPENGRC_API_URL is not read (#5257).

An operator can point XTM One at a platform's internal API URL with
``OPENCTI_API_URL`` / ``OPENAEV_API_URL`` / ``OPENCRQ_API_URL``. The former
``OPENGRC_API_URL`` name is ignored, and a registration under the former
``opengrc`` / ``openbas`` identifier is refused.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import helpers as helpers_api
from app.api.v1 import platform
from app.core.config import settings
from app.core.security import decrypt_value
from app.enterprise.licensing import clear_license_cache
from app.models.integration import Integration

_ALL_VARS = ("OPENCTI_API_URL", "OPENAEV_API_URL", "OPENCRQ_API_URL", "OPENGRC_API_URL")
_TOKEN = "test-registration-token"
# The cache key ``resolve_xtm_license`` resolves through.
_XTM_CACHE_KEY = "xtm"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in _ALL_VARS:
        monkeypatch.delenv(var, raising=False)


def test_no_override_returns_the_current_name():
    assert platform._resolve_api_url_override("opencrq") == ("", "OPENCRQ_API_URL")


@pytest.mark.parametrize("provider", ["opencti", "openaev", "opencrq"])
def test_each_platform_reads_its_own_variable(monkeypatch, provider):
    var = f"{provider.upper()}_API_URL"
    monkeypatch.setenv(var, " http://internal:8080 ")
    assert platform._resolve_api_url_override(provider) == ("http://internal:8080", var)


def test_the_former_name_is_not_read(monkeypatch):
    monkeypatch.setenv("OPENGRC_API_URL", "http://opengrc:4000")
    assert platform._resolve_api_url_override("opencrq") == ("", "OPENCRQ_API_URL")
    assert not hasattr(platform, "LEGACY_API_URL_REMOVAL_DATE")
    assert not hasattr(platform, "_LEGACY_PLATFORM_IDENTIFIERS")


class _Result:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _Session:
    """Just enough ``AsyncSession`` for ``register_platform``: nothing is
    registered yet, and every row the route adds is kept."""

    def __init__(self) -> None:
        self.added: list[object] = []

    async def execute(self, _statement: object) -> _Result:
        return _Result(None)

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def refresh(self, _obj: object) -> None:
        return None


@pytest.fixture
def register(monkeypatch):
    """``POST /api/v1/platform/register`` through the real route. Returns the
    response, and the ``base_url`` stored on the platform's integration when
    it registered."""

    async def _no_intent_sync(*_args, **_kwargs) -> None:
        return None

    async def _no_owner(_db) -> None:
        return None

    async def _load_ps(_db) -> SimpleNamespace:
        return SimpleNamespace(
            enterprise_license=None,
            created_at=datetime.now(UTC) - timedelta(days=30),
        )

    monkeypatch.setattr(settings, "platform_registration_token", _TOKEN)
    monkeypatch.setattr(settings, "enterprise_license", "")
    monkeypatch.setattr(platform, "_load_ps", _load_ps)
    monkeypatch.setattr(platform, "_sync_platform_intents", _no_intent_sync)
    monkeypatch.setattr(helpers_api, "resolve_company_managed_owner_id", _no_owner)
    clear_license_cache(_XTM_CACHE_KEY)

    def _call(identifier: str):
        session = _Session()
        app = FastAPI()
        app.include_router(platform.router, prefix="/api/v1/platform")
        app.dependency_overrides[platform.get_db] = lambda: session
        response = TestClient(app).post(
            "/api/v1/platform/register",
            json={
                "platform_identifier": identifier,
                "platform_url": "https://platform.example",
            },
            headers={"Authorization": f"Bearer {_TOKEN}"},
        )
        if response.status_code != 200:
            return response, None
        (integration,) = [row for row in session.added if isinstance(row, Integration)]
        return response, json.loads(decrypt_value(integration.extra_config_enc))["base_url"]

    yield _call
    clear_license_cache(_XTM_CACHE_KEY)


def test_registration_calls_the_platform_on_its_own_variable(register, monkeypatch):
    monkeypatch.setenv("OPENCRQ_API_URL", "http://opencrq-internal:4000")
    monkeypatch.setenv("OPENGRC_API_URL", "http://opengrc-internal:4000")
    response, base_url = register("opencrq")
    assert response.status_code == 200, response.text
    assert base_url == "http://opencrq-internal:4000"


@pytest.mark.parametrize("identifier", ["opengrc", "openbas"])
def test_a_former_identifier_is_refused(register, identifier):
    response, base_url = register(identifier)
    assert response.status_code == 422
    assert identifier in response.text
    assert base_url is None
