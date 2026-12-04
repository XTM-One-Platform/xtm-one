"""A provider that refuses a sign-in answers the callback with ``error`` and no
``code``: the browser goes back to the page the sign-in started from.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

import app.api.oauth_callbacks as callbacks

# Fixed: it is part of the test ids, which every xdist worker must collect alike.
ENTITY_ID = "00000000-0000-4000-8000-000000000001"


async def _call(monkeypatch, query, state_data):
    get_state = AsyncMock(return_value=state_data)
    monkeypatch.setattr(callbacks, "get_state_data", get_state)
    response = await callbacks.oauth_callback(SimpleNamespace(query_params=query), db=None)
    return urlsplit(response.headers["location"]), get_state


@pytest.mark.parametrize(
    ("state_data", "path"),
    [
        ({"integration_id": ENTITY_ID, "provider": "microsoft"}, f"/integrations/{ENTITY_ID}"),
        ({"entity_type": "mcp_server", "entity_id": ENTITY_ID}, f"/mcp-servers/{ENTITY_ID}"),
        (None, "/integrations"),
    ],
)
async def test_refusal_returns_to_where_the_sign_in_started(monkeypatch, state_data, path):
    query = {"error": "access_denied", "state": "s", "error_description": "<b>click me</b>"}

    location, get_state = await _call(monkeypatch, query, state_data)

    assert location.path.endswith(path)
    assert parse_qs(location.query) == {"error": ["authorization_denied"]}
    get_state.assert_awaited_once_with("s")


@pytest.mark.parametrize(
    ("error", "code"),
    [("consent_required", "authorization_denied"), ("invalid_scope", "authorization_failed")],
)
async def test_refusal_carries_only_our_own_codes(monkeypatch, error, code):
    location, _ = await _call(monkeypatch, {"error": error}, None)

    assert parse_qs(location.query) == {"error": [code]}


async def test_a_callback_with_neither_code_nor_error_is_still_refused(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await _call(monkeypatch, {"state": "s"}, None)

    assert exc.value.status_code == 400
