# SPDX-License-Identifier: Apache-2.0

"""``GET /platform/config`` before sign-in: only what the sign-in page reads."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db
from app.api.v1 import platform as platform_api

pytestmark = pytest.mark.asyncio

Read = Callable[..., Awaitable[dict[str, Any]]]

FULL = platform_api.PlatformConfigResponse(
    instance_id="an-instance",
    platform_mode="xtm_one",
    platform_name="Our platform",
    platform_description="Ours",
    platform_theme_color="#000",
    platform_default_accent_color="#000",
    platform_default_background_color="#000",
    platform_og_image="",
    platform_login_message="Welcome",
    platform_language="fr",
    platform_version="1.2.3",
    license_required=False,
    license_valid=True,
    license_customer="A customer",
    license_type="standard",
    license_expiration="2030-01-01",
    features=platform_api.PlatformFeatures(
        ai_adoption=True, all_integrations=True, all_templates=True, has_ee_platform=True, active_registration_count=2
    ),
    xtm_license=platform_api.XTMLicense(valid=True, customer="A customer"),
    integration_status=platform_api.PlatformIntegrationStatus(linked=True, last_checked_at="2029-01-01T00:00:00Z"),
    agentic_enabled=True,
    agentic_quotas=platform_api.AgenticQuotas(daily=1, monthly=2, yearly=3),
    agentic_source="xtm_license",
    edition="enterprise",
    chat_enabled=True,
    disable_code_interpreter=False,
    disable_custom_tools=False,
    disable_custom_variables=False,
    ai_catalog_enabled=True,
    ai_enabled=True,
)
WHOLE = FULL.model_dump(mode="json")
# What a caller who is not signed in still reads.
KEPT = {
    *(name for name in WHOLE if name.startswith("platform_") and name != "platform_version"),
    "license_required",
    "license_valid",
    "agentic_enabled",
    "edition",
    "chat_enabled",
    "ai_catalog_enabled",
    "ai_enabled",
}


@pytest.fixture
def read(monkeypatch):
    """Reads the endpoint over HTTP; the session ``good`` is the only valid one."""

    async def _user(credentials, _db, _request):
        if credentials.credentials != "good":
            raise HTTPException(status_code=401, detail="Invalid token")
        return SimpleNamespace()

    monkeypatch.setattr(platform_api, "_platform_config", AsyncMock(return_value=FULL))
    monkeypatch.setattr(platform_api, "get_current_user_ungated", _user)
    app = FastAPI()
    app.add_api_route("/config", platform_api.get_platform_config)
    app.dependency_overrides[get_db] = lambda: None

    async def _read(token: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/config", headers=headers)
        assert response.status_code == 200
        return response.json()

    return _read


async def test_a_signed_in_caller_reads_every_field(read: Read) -> None:
    assert await read("good") == WHOLE


@pytest.mark.parametrize("token", [None, "expired"])
async def test_the_sign_in_page_still_has_what_it_reads(read: Read, token: str | None) -> None:
    answer = await read(token)
    # Same shape, so a client that reads a field never breaks on its absence.
    assert set(answer) == set(WHOLE)
    assert {name for name in KEPT if answer[name] != WHOLE[name]} == set()
    text = str(answer)
    for hidden in ("an-instance", "1.2.3", "A customer", "standard", "2030-01-01"):
        assert hidden not in text
    assert answer["xtm_license"] is None
    assert answer["features"]["active_registration_count"] == 0
    assert answer["integration_status"] == platform_api.PlatformIntegrationStatus().model_dump(mode="json")
    assert answer["disable_custom_tools"] is True


async def test_every_field_is_either_kept_or_hidden(read: Read) -> None:
    """A new field is anonymous only once it is listed in ``KEPT``."""
    answer = await read()
    assert {name for name in WHOLE if answer[name] == WHOLE[name]} == KEPT
