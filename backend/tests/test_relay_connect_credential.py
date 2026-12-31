"""``/relays/connect`` reads the relay credential from the ``Authorization`` header only."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.v1 import relays

_CREDENTIAL = "rly-test-credential"


@pytest.fixture
def connect(monkeypatch):
    """Open the real route; ``connect.resolved`` lists the credentials it looked up."""
    relay = SimpleNamespace(name="relay")
    resolved: list[str] = []

    @asynccontextmanager
    async def _session():
        yield object()

    async def _resolve(token, _db):
        resolved.append(token)
        return relay if token == _CREDENTIAL else None

    async def _serve(websocket, served):
        assert served is relay
        await websocket.send_text("served")
        await websocket.close()

    monkeypatch.setattr(relays, "relays_active", lambda: True)
    monkeypatch.setattr(relays, "resolve_relay_credential", _resolve)
    monkeypatch.setattr(relays.relay_transport, "serve_relay_websocket", _serve)
    monkeypatch.setattr(relays.settings, "relay_min_supported_version", "")
    monkeypatch.setattr("app.core.database.async_session", _session)
    app = FastAPI()
    app.include_router(relays.router, prefix="/api/v1/relays")
    client = TestClient(app)

    def _connect(query: str = "", headers: dict[str, str] | None = None):
        return client.websocket_connect(f"/api/v1/relays/connect{query}", headers=headers or {})

    _connect.resolved = resolved
    return _connect


@pytest.mark.parametrize("scheme", ["Bearer", "bearer"])
def test_a_relay_connects_with_the_authorization_header(connect, scheme):
    with connect("?version=1.2.3", {"Authorization": f"{scheme} {_CREDENTIAL}"}) as websocket:
        assert websocket.receive_text() == "served"

    assert connect.resolved == [_CREDENTIAL]


def test_a_credential_sent_only_as_a_query_parameter_is_refused(connect):
    with pytest.raises(WebSocketDisconnect) as refused, connect(f"?version=1.2.3&token={_CREDENTIAL}"):
        pass

    assert refused.value.code == 4401
    assert _CREDENTIAL not in connect.resolved
