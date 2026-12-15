"""A decline fallback model the primary's provider does not serve is skipped (#3545).

The AI Gateway serves only what the issuer's policy allows: an Opus 5.5 cyber
decline handed to ``claude-opus-4-8`` cost a ``403 policy_denied`` before the
usual chain answered. A fallback outside the gateway's catalog (configured
``available_models`` or its ``/v1/models`` listing) is now skipped, with a
WARNING, and the chain follows.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from app.llm.gateway_provider import (FiligranGatewayProvider, StaticTokenAuth,
                                      _gateway_http_client)
from app.llm.router import FailoverLLMProvider
from tests.test_decline_fallback_models import (_PATHS, _SONNET, _messages,
                                                _Provider)

_OPUS = "claude-opus-5-5"
_OPUS_4_8 = "claude-opus-4-8"


class _Serving(_Provider):
    """A :class:`_Provider` that serves only *served*."""

    def __init__(self, *args, served: set[str], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.served = served

    async def serves_chat_model(self, model: str) -> bool:
        return model in self.served


async def test_an_unserved_decline_fallback_is_skipped_for_the_chain(caplog):
    primary = _Serving(declines={_OPUS: "cyber"}, served={_OPUS}, config_id="gw-config")
    other = _Provider("openai")
    wrapper = FailoverLLMProvider(primary=primary, fallbacks=[other])

    with caplog.at_level(logging.WARNING, logger="app.llm.router"):
        response = await wrapper.chat(_messages(), model=_OPUS)

    assert response.content == "answered by None"
    assert primary.models_called == [_OPUS]
    assert other.models_called == [None]
    warning = next(r for r in caplog.records if _OPUS_4_8 in r.getMessage())
    assert warning.levelno == logging.WARNING
    assert _OPUS in warning.getMessage() and "gw-config" in warning.getMessage()
    assert "policy" in warning.getMessage()


@pytest.mark.parametrize("call", _PATHS)
async def test_only_the_unserved_one_of_several_is_skipped(call):
    primary = _Serving(declines={_SONNET: "cyber"}, served={_SONNET, _OPUS_4_8}, errors={})
    primary.declines["claude-sonnet-5"] = "cyber"  # never asked: not served
    wrapper = FailoverLLMProvider(primary=primary, fallbacks=[])

    assert await call(wrapper) == f"answered by {_OPUS_4_8}"
    assert primary.models_called == [_SONNET, _OPUS_4_8]


async def test_a_provider_serves_every_model_by_default():
    primary = _Provider(declines={_OPUS: "cyber"})
    wrapper = FailoverLLMProvider(primary=primary, fallbacks=[])

    assert (await wrapper.chat(_messages(), model=_OPUS)).content == f"answered by {_OPUS_4_8}"


# ── What the gateway says it serves ────────────────────────────────────────


def _listing(models: list[str]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "object": "list",
            "data": [{"id": m, "object": "model", "created": 1, "owned_by": "anthropic"} for m in models],
        },
    )


def _provider(handler, catalog: tuple[str, ...] = ()) -> FiligranGatewayProvider:
    client = _gateway_http_client(StaticTokenAuth("tok"), "tok", transport=httpx.MockTransport(handler))
    provider = FiligranGatewayProvider(api_key="http://gateway.local||||tok", http_client=client)
    provider.catalog_models = catalog
    return provider


def _gateway(listed: list[str] | None, catalog: tuple[str, ...] = ()) -> tuple[FiligranGatewayProvider, list]:
    listings: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        listings.append(request.url.path)
        if listed is None:
            return httpx.Response(500, json={"error": {"message": "down"}})
        return _listing(listed)

    return _provider(handler, catalog), listings


async def _served(provider: FiligranGatewayProvider, model: str) -> bool:
    """The answer once the listing the check started is read."""
    await provider.serves_chat_model(model)
    if provider._listing_refresh is not None:
        await provider._listing_refresh
    return await provider.serves_chat_model(model)


async def test_the_gateway_serves_a_listed_model():
    provider, _ = _gateway([_OPUS, _OPUS_4_8])
    assert await _served(provider, _OPUS_4_8) is True


async def test_the_gateway_does_not_serve_an_unlisted_model_and_asks_once():
    provider, listings = _gateway([_OPUS])
    assert await _served(provider, _OPUS_4_8) is False
    assert await provider.serves_chat_model(_OPUS_4_8) is False
    assert len(listings) == 1


async def test_the_gateway_serves_a_model_of_its_configured_catalog_without_listing():
    provider, listings = _gateway([_OPUS], catalog=(_OPUS, _OPUS_4_8))
    assert await provider.serves_chat_model(_OPUS_4_8) is True
    assert listings == []


async def test_a_failed_listing_keeps_the_fallback_and_is_not_asked_again_for_each():
    provider, listings = _gateway(None)
    assert await _served(provider, _OPUS_4_8) is True
    assert await provider.serves_chat_model("claude-sonnet-5") is True
    assert len(listings) == 1


async def test_a_model_dropped_from_the_listing_is_no_longer_served():
    listed = [_OPUS, _OPUS_4_8]
    provider, _ = _gateway(listed)
    assert await _served(provider, _OPUS_4_8) is True
    listed.remove(_OPUS_4_8)
    provider._listed_defaults_until = 0.0  # the listing went stale
    assert await provider.serves_chat_model(_OPUS_4_8) is True  # the one in hand answers meanwhile
    assert await _served(provider, _OPUS_4_8) is False


async def test_a_hanging_listing_never_holds_the_check():
    hang = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        await hang.wait()
        return _listing([_OPUS])

    provider = _provider(handler)
    assert await asyncio.wait_for(provider.serves_chat_model(_OPUS_4_8), 1) is True
    hang.set()
    await provider._listing_refresh


async def test_an_older_listing_landing_late_is_not_published():
    """Aikido on #3552: the newer policy snapshot must win whatever order the answers arrive in."""
    older_asked, older_may_answer = asyncio.Event(), asyncio.Event()
    answers = iter([[_OPUS, _OPUS_4_8], [_OPUS]])

    async def handler(request: httpx.Request) -> httpx.Response:
        models = next(answers)
        if _OPUS_4_8 in models:
            older_asked.set()
            await older_may_answer.wait()
        return _listing(models)

    provider = _provider(handler)
    older = asyncio.create_task(provider.list_models())
    await older_asked.wait()
    await provider.list_models()
    older_may_answer.set()
    await older

    assert await provider.serves_chat_model(_OPUS_4_8) is False
