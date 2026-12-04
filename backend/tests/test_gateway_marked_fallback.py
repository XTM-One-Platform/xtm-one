"""#2596: with no fallback model set, failover tries the one the AI Gateway marks.

A gateway-only install has no other provider to fail over to, so without a
model set by hand the chain was empty.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.api.v1 import settings as settings_api
from app.llm import router
from app.llm.base import BaseLLMProvider
from app.llm.router import FailoverLLMProvider

GATEWAY = "filigran_gateway"


class _Gateway(BaseLLMProvider):
    provider_name = GATEWAY
    default_model = "default"

    def __init__(self, marks: dict[str, str]):
        self.marks = marks
        self.asked: list[str] = []

    async def chat(self, messages, model=None, **kwargs):
        raise NotImplementedError

    async def chat_stream(self, messages, model=None, **kwargs):
        raise NotImplementedError
        yield ""

    async def embed(self, text, model=None):
        return []

    async def list_models(self):
        return []

    async def marked_default_model(self, kind: str) -> str | None:
        self.asked.append(kind)
        return self.marks.get(kind)


def _gateway_config(models=("gpt-6", "gpt-6-mini")):
    return SimpleNamespace(
        id=uuid.uuid4(),
        provider=GATEWAY,
        available_models=list(models),
        default_model="gpt-6",
        is_default=True,
        created_at=None,
        user_id=None,
    )


def _settings(fallback_model=None, fallback_provider_id=None):
    return SimpleNamespace(
        agent_default_model=None,
        agent_default_provider_id=None,
        fallback_model=fallback_model,
        fallback_provider_id=fallback_provider_id,
    )


@pytest.fixture
def gateway(monkeypatch):
    provider = _Gateway({"fallback": "gpt-6-mini"})

    async def _cached(config):
        return provider

    monkeypatch.setattr(router, "_cached_provider", _cached)
    monkeypatch.setattr(router, "_get_cached_provider", lambda _cfg: provider)
    return provider


# ── The resolution ──────────────────────────────────────────────────────


def test_the_marked_model_is_the_fallback_when_none_is_set(gateway):
    config = _gateway_config()
    marked = asyncio.run(router.gateway_marked_fallback([config], _settings()))
    assert marked == (config, "gpt-6-mini")
    assert router.resolve_configured_fallback([config], _settings(), current_model="gpt-6", marked=marked) == (
        "gpt-6-mini",
        config,
    )


def test_a_model_set_in_settings_wins(gateway):
    config = _gateway_config()
    ps = _settings(fallback_model="gpt-6", fallback_provider_id=config.id)
    assert asyncio.run(router.gateway_marked_fallback([config], ps)) is None
    assert gateway.asked == []


def test_the_marked_model_is_no_fallback_for_itself(gateway):
    config = _gateway_config()
    marked = (config, "gpt-6-mini")
    assert router.resolve_configured_fallback([config], _settings(), current_model="gpt-6-mini", marked=marked) == (
        None,
        None,
    )


def test_no_gateway_or_no_mark_means_no_fallback(gateway):
    other = SimpleNamespace(id=uuid.uuid4(), provider="openai", available_models=["gpt-4o"])
    assert asyncio.run(router.gateway_marked_fallback([other], _settings())) is None
    gateway.marks.clear()
    assert asyncio.run(router.gateway_marked_fallback([_gateway_config()], _settings())) is None


# ── The consumers ───────────────────────────────────────────────────────


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, configs):
        self._results = [_Result(configs)]

    async def execute(self, _statement):
        return self._results.pop(0) if self._results else _Result([])


def _platform_settings(monkeypatch, ps):
    async def _ps(_db):
        return ps

    monkeypatch.setattr("app.api.v1.platform_settings_helpers.get_platform_settings", _ps)


def test_a_gateway_only_chat_fails_over_to_the_marked_model(monkeypatch, gateway):
    config = _gateway_config()
    _platform_settings(monkeypatch, _settings())

    provider, model = asyncio.run(router.get_llm_for_user(_Session([config]), user_id=None, model_override="gpt-6"))

    assert model == "gpt-6"
    assert isinstance(provider, FailoverLLMProvider)
    assert provider.has_configured_fallbacks
    assert provider._fallback_model == "gpt-6-mini"
    assert provider._fallback_model_config is config


def test_the_budget_downgrade_follows(monkeypatch, gateway):
    config = _gateway_config()
    _platform_settings(monkeypatch, _settings())
    target = asyncio.run(router.resolve_fallback_model_provider(_Session([config]), current_model="gpt-6"))
    assert target == (gateway, "gpt-6-mini")


def test_settings_names_the_marked_fallback(monkeypatch, gateway):
    config = _gateway_config()
    _platform_settings(monkeypatch, _settings())

    async def _ai(_db):
        return True

    async def _none(*_a, **_kw):
        raise ValueError("none")

    monkeypatch.setattr("app.services.ai_state.is_ai_enabled", _ai)
    monkeypatch.setattr(router, "get_image_provider", _none)
    monkeypatch.setattr(router, "get_speech_provider", _none)
    user = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com")

    answer = asyncio.run(settings_api.media_models_in_use(user=user, db=_Session([config]))).model_dump()

    assert answer["fallback"] == {
        "model": "gpt-6-mini",
        "provider": GATEWAY,
        "provider_id": str(config.id),
        "access_restricted": False,
        "deprecated": False,
        "retires_at": None,
        "replacement": None,
    }


def test_a_gateway_that_cannot_be_built_marks_none(monkeypatch):
    async def _unreadable(_config):
        raise RuntimeError("The secret could not be read from its vault")

    monkeypatch.setattr(router, "_cached_provider", _unreadable)
    assert asyncio.run(router.gateway_marked_fallback([_gateway_config()], _settings())) is None


def test_an_unreadable_gateway_never_hides_the_next_ones_mark(monkeypatch, gateway):
    """#3777: the first gateway raising, the second's mark is the fallback."""
    unreadable, marking = _gateway_config(), _gateway_config()

    async def _cached(config):
        if config is unreadable:
            raise RuntimeError("The secret could not be read from its vault")
        return gateway

    monkeypatch.setattr(router, "_cached_provider", _cached)
    assert asyncio.run(router.gateway_marked_fallback([unreadable, marking], _settings())) == (
        marking,
        "gpt-6-mini",
    )


def test_an_unreadable_gateway_never_hides_the_next_ones_embedding_flag(monkeypatch, gateway):
    """#3777: embedding adoption reads each gateway on its own; one raising is skipped."""
    from app.llm import gateway_embedding_default

    unreadable, flagging = _gateway_config(), _gateway_config()
    gateway.marks["embedding"] = "text-embedding-3-large"

    async def _cached(config):
        if config is unreadable:
            raise RuntimeError("The secret could not be read from its vault")
        return gateway

    monkeypatch.setattr(router, "_cached_provider", _cached)
    flagged = asyncio.run(gateway_embedding_default._flagged([unreadable, flagging], None))
    assert flagged == [(flagging, gateway, "text-embedding-3-large")]
