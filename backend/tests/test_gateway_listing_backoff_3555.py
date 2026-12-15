"""#3555: a gateway that rejects the credential (401/403) is not listed again several times a second."""

import logging
import uuid

import httpx
import pytest
from app.llm import gateway_provider
from app.llm.gateway_provider import (FiligranGatewayProvider, XtmJwtAuth,
                                      _normalize_url)

GATEWAY_URL = "http://gateway.local:8080"


def _provider(handler, api_key: str = GATEWAY_URL) -> FiligranGatewayProvider:
    return FiligranGatewayProvider(
        api_key=api_key,
        http_client=httpx.AsyncClient(
            auth=XtmJwtAuth(_normalize_url(GATEWAY_URL)), transport=httpx.MockTransport(handler)
        ),
    )


class _Gateway:
    def __init__(self, status: int = 401):
        self.status = status
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "invalid token"}})
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [{"id": "gpt-x", "object": "model", "owned_by": "openai", "types": ["chat"]}],
            },
        )


@pytest.fixture(autouse=True)
def _identity():
    from app.llm.identity import LLMCallerIdentity, _llm_caller

    token = _llm_caller.set(LLMCallerIdentity(user_id=uuid.uuid4(), email="a@example.com", source="test"))
    yield
    _llm_caller.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_a_rejected_listing_is_not_sent_again_within_the_back_off(status):
    gateway = _Gateway(status)
    provider = _provider(gateway)

    for _ in range(5):
        with pytest.raises(RuntimeError, match="rejected"):
            await provider.list_models()

    assert gateway.calls == 1


@pytest.mark.asyncio
async def test_the_back_off_holds_across_provider_instances():
    # The seed and the catalog announcements build a fresh provider per call.
    gateway = _Gateway()
    with pytest.raises(RuntimeError):
        await _provider(gateway).list_models()
    with pytest.raises(RuntimeError):
        await _provider(gateway).list_embedding_models()

    assert gateway.calls == 1


@pytest.mark.asyncio
async def test_an_embedding_owner_lookup_does_not_list_on_every_call():
    listings = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal listings
        if request.url.path.endswith("/models"):
            listings += 1
        return httpx.Response(401, json={"error": {"message": "invalid token"}})

    provider = _provider(handler)
    for _ in range(5):
        with pytest.raises(RuntimeError):
            await provider.embed("hi", model="text-embedding-3-small")

    assert listings == 1


@pytest.mark.asyncio
async def test_another_credential_is_not_held_off():
    gateway = _Gateway()
    with pytest.raises(RuntimeError):
        await _provider(gateway).list_models()
    gateway.status = 200

    assert await _provider(gateway, f"{GATEWAY_URL}||||new-token").list_models() == ["gpt-x"]


@pytest.mark.asyncio
async def test_listed_again_once_the_back_off_expires_and_it_grows_while_rejected(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(gateway_provider.time, "monotonic", lambda: now[0])
    gateway = _Gateway()
    provider = _provider(gateway)

    with pytest.raises(RuntimeError):
        await provider.list_models()
    now[0] += gateway_provider._AUTH_BACKOFF_MIN_SECONDS + 1
    with pytest.raises(RuntimeError):
        await provider.list_models()
    assert gateway.calls == 2

    # Doubled: the first window's length no longer suffices.
    now[0] += gateway_provider._AUTH_BACKOFF_MIN_SECONDS + 1
    with pytest.raises(RuntimeError):
        await provider.list_models()
    assert gateway.calls == 2

    now[0] += gateway_provider._AUTH_BACKOFF_MAX_SECONDS
    gateway.status = 200
    assert await provider.list_models() == ["gpt-x"]
    # A success clears it: a later rejection starts from the shortest window.
    gateway.status = 401
    with pytest.raises(RuntimeError):
        await provider.list_models()
    now[0] += gateway_provider._AUTH_BACKOFF_MIN_SECONDS + 1
    with pytest.raises(RuntimeError):
        await provider.list_models()
    assert gateway.calls == 5


@pytest.mark.asyncio
async def test_the_rejection_is_logged_once_per_window_at_warning(caplog):
    gateway = _Gateway()
    provider = _provider(gateway)
    with caplog.at_level(logging.WARNING, logger="app.llm.gateway_provider"):
        for _ in range(5):
            with pytest.raises(RuntimeError):
                await provider.list_models()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "rejected" in r.getMessage()]
    assert len(warnings) == 1
    assert "401" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_a_server_error_is_not_held_off():
    gateway = _Gateway(500)
    provider = _provider(gateway)
    provider.client = provider.client.with_options(max_retries=0)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await provider.list_models()

    assert gateway.calls == 2


@pytest.mark.asyncio
async def test_the_background_refresh_does_not_log_the_held_rejection_again(monkeypatch, caplog):
    now = [1000.0]
    monkeypatch.setattr(gateway_provider.time, "monotonic", lambda: now[0])
    gateway = _Gateway()
    provider = _provider(gateway)
    with caplog.at_level(logging.WARNING, logger="app.llm.gateway_provider"):
        await provider.marked_default_model("chat")
        now[0] += gateway_provider._AUTH_BACKOFF_MIN_SECONDS + 1
        await provider.marked_default_model("chat")
        # The refresh retries every 30 s; the second window lasts 60.
        now[0] += gateway_provider._AUTH_BACKOFF_MIN_SECONDS + 1
        await provider.marked_default_model("chat")

    assert gateway.calls == 2
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 2
