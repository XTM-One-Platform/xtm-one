# SPDX-License-Identifier: Apache-2.0

"""A direct LM Studio request carries the server's Host header."""

from types import SimpleNamespace

import httpx
import pytest

from app.services import lmstudio_llm_provider as provider


async def test_rerouted_request_names_the_server(monkeypatch: pytest.MonkeyPatch):
    sent: list[httpx.Request] = []

    async def target(_config_id):
        return SimpleNamespace(connection=SimpleNamespace(base_url="http://gpu-host:1234", token=""), route=None)

    async def send(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(provider, "resolve_target", target)
    monkeypatch.setattr(provider, "_send_direct", send)

    request = httpx.Request("POST", f"{provider.PLACEHOLDER_ROOT.rstrip('/')}/v1/chat/completions", json={})
    await provider.IntegrationTransport(None).handle_async_request(request)

    assert sent[0].headers.get_list("host") == ["gpu-host:1234"]
