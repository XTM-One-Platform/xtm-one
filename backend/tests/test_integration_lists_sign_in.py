"""The integration types and events lists follow the catalog's rule: a signed-in caller only."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.api import deps
from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.api.v1.integrations import INTEGRATION_TYPES
from app.main import application

TYPES = "/api/v1/integrations/types"
EVENTS = "/api/v1/integrations/events"


async def _get(path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(application.dependency_overrides, deps.get_current_user, lambda: SimpleNamespace())


@pytest.mark.parametrize("path", [TYPES, EVENTS])
async def test_a_signed_out_caller_is_refused(path: str) -> None:
    response = await _get(path)
    assert response.status_code == 401, response.text


async def test_a_signed_in_caller_reads_every_type(signed_in: None) -> None:
    response = await _get(TYPES)
    assert response.status_code == 200, response.text
    served = {item["key"]: item for item in response.json()}
    assert served.keys() == INTEGRATION_TYPES.keys()
    for key, expected in INTEGRATION_TYPES.items():
        assert expected.items() <= served[key].items()


async def test_a_signed_in_caller_reads_the_events_of_every_provider(signed_in: None) -> None:
    response = await _get(EVENTS)
    assert response.status_code == 200, response.text
    catalog: dict[str, Any] = dict(PROVIDER_CATALOG)
    expected = {key: spec["available_events"] for key, spec in catalog.items() if spec.get("available_events")}
    assert expected
    assert response.json() == expected
