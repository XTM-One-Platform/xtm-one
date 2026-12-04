"""#3778: Settings says when an empty default leaves a type with no model on the AI Gateway.

Each empty default reads "automatic" (a model resolves), "not_configured" (the
gateway marks none) or "unknown" (the gateway listing could not be read).
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.api.v1 import settings as settings_api
from app.llm import router
from app.llm.gateway_provider import FiligranGatewayProvider

GATEWAY = "filigran_gateway"
SLOTS = ("chat", "embedding", "image", "speech", "fallback", "image_fallback", "speech_fallback")


class _Gateway:
    provider_name = GATEWAY

    def __init__(self, marks: dict[str, str], *, read: bool = True):
        self.marks = marks
        self.listing_read = read

    async def marked_default_model(self, kind: str) -> str | None:
        return self.marks.get(kind) if self.listing_read else None


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalar_one_or_none(self):
        return None

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _Session:
    def __init__(self, configs):
        self.configs = configs

    async def execute(self, _statement):
        return _Result(self.configs)


def _ps(**fields):
    base = dict.fromkeys(
        (
            "agent_default_model",
            "embedding_model",
            "embedding_provider",
            "embedding_provider_id",
            "image_model",
            "image_provider_id",
            "speech_model",
            "speech_provider_id",
            "fallback_model",
            "image_fallback_model",
            "image_fallback_provider_id",
            "speech_fallback_model",
            "speech_fallback_provider_id",
            "music_fallback_model",
            "music_fallback_provider_id",
            "speech_fallback_voice",
        )
    )
    base.update(fields)
    return SimpleNamespace(**base)


def _config(provider=GATEWAY, **fields):
    base = {"display_name": None, "is_default": False, "default_model": None, "available_models": None}
    return SimpleNamespace(id=uuid.uuid4(), provider=provider, **{**base, **fields})


@pytest.fixture
def platform(monkeypatch):
    state = SimpleNamespace(ps=_ps(), providers={}, configs=[])

    async def _cached(config):
        found = state.providers[config.id]
        if isinstance(found, Exception):
            raise found
        return found

    async def _get_ps(_db):
        return state.ps

    async def _routing(_db, _user_id, configs):
        return SimpleNamespace(team_first=list(configs), is_reserved=lambda _m: False)

    async def _ai(_db):
        return True

    async def _no_media(*_a, **_kw):
        raise ValueError("none")

    async def _no_fallback(*_a, **_kw):
        return None, None

    monkeypatch.setattr(router, "_cached_provider", _cached)
    monkeypatch.setattr(router, "_get_platform_settings", _get_ps)
    monkeypatch.setattr(router, "provider_routing", _routing)
    monkeypatch.setattr("app.services.ai_state.is_ai_enabled", _ai)
    monkeypatch.setattr(router, "get_image_provider", _no_media)
    monkeypatch.setattr(router, "get_speech_provider", _no_media)
    monkeypatch.setattr(router, "platform_fallback_for", _no_fallback)

    async def _no_retirements(_db, items):
        return items

    monkeypatch.setattr(settings_api, "_mark_retirements", _no_retirements)

    def add(provider, config):
        state.configs.append(config)
        state.providers[config.id] = provider
        return config

    state.add = add
    return state


def _answer(platform):
    db = _Session(platform.configs)
    return asyncio.run(settings_api.media_models_in_use(user=SimpleNamespace(id=None, email=None), db=db)).model_dump()


def test_a_gateway_marking_no_default_leaves_every_empty_type_not_configured(platform):
    platform.add(_Gateway({}), _config())
    answer = _answer(platform)
    assert answer["states"] == dict.fromkeys(SLOTS, "not_configured")


def test_an_unreadable_gateway_listing_is_unknown_not_unconfigured(platform):
    platform.add(_Gateway({}, read=False), _config())
    assert _answer(platform)["states"] == dict.fromkeys(SLOTS, "unknown")


def test_a_gateway_that_cannot_be_built_is_unknown(platform):
    platform.add(RuntimeError("The secret could not be read from its vault"), _config())
    assert _answer(platform)["states"] == dict.fromkeys(SLOTS, "unknown")


def test_marked_chat_and_embedding_defaults_are_named_automatic(platform):
    config = platform.add(_Gateway({"chat": "chat-marked", "embedding": "embed-marked"}), _config())
    answer = _answer(platform)
    for slot, model in (("chat", "chat-marked"), ("embedding", "embed-marked")):
        assert answer[slot] == {**answer[slot], "model": model, "provider": GATEWAY, "provider_id": str(config.id)}
        assert answer["states"][slot] == "automatic"
    assert answer["states"]["image"] == "not_configured"


def test_a_resolved_image_default_is_automatic(platform, monkeypatch):
    config = platform.add(_Gateway({}), _config())
    provider = SimpleNamespace(provider_name=GATEWAY, provider_config_id=config.id)

    async def _image(_db, *, user_id=None):
        return provider, "image-a"

    monkeypatch.setattr(router, "get_image_provider", _image)
    assert _answer(platform)["states"]["image"] == "automatic"


def test_a_saved_default_has_no_state(platform):
    platform.ps.agent_default_model = "gpt-x"
    platform.ps.embedding_model = "embed-x"
    platform.ps.image_model = "image-x"
    platform.ps.speech_model = "speech-x"
    platform.ps.fallback_model = "fb-x"
    platform.ps.image_fallback_model = "ifb-x"
    platform.ps.speech_fallback_model = "sfb-x"
    platform.add(_Gateway({}), _config())
    assert _answer(platform)["states"] == {}


def test_no_gateway_keeps_the_neutral_empty_state(platform):
    platform.add(SimpleNamespace(provider_name="openai"), _config("openai", default_model="gpt-4o"))
    answer = _answer(platform)
    # Embedding and chat resolve to the provider's own defaults; nothing else warns.
    assert answer["states"] == {"chat": "automatic", "embedding": "automatic"}
    assert answer["chat"]["model"] == "gpt-4o"
    assert answer["embedding"]["model"] == router.EMBEDDING_DEFAULTS["openai"]


def test_one_unreadable_gateway_does_not_hide_the_next_marked_one(platform):
    platform.add(_Gateway({}, read=False), _config())
    config = platform.add(_Gateway({"chat": "chat-marked"}), _config())
    answer = _answer(platform)
    assert answer["states"]["chat"] == "automatic"
    assert answer["chat"]["provider_id"] == str(config.id)
    assert answer["states"]["image"] == "unknown"


def test_gateway_mark_reports_an_unread_listing():
    gateway = FiligranGatewayProvider.__new__(FiligranGatewayProvider)
    gateway._listing_read = False
    assert gateway.listing_read is False
    gateway._listing_read = True
    assert gateway.listing_read is True


def test_a_gateway_config_naming_a_real_chat_model_is_automatic(platform):
    config = platform.add(_Gateway({}), _config(default_model="gpt-6", available_models=["gpt-6"]))
    answer = _answer(platform)
    assert answer["states"]["chat"] == "automatic"
    assert answer["chat"]["model"] == "gpt-6" and answer["chat"]["provider_id"] == str(config.id)


def test_the_general_assistant_model_answers_an_empty_agent_default(platform):
    platform.add(_Gateway({}), _config())
    ga = SimpleNamespace(llm_model="claude-x", llm_provider=GATEWAY, llm_provider_id=None)

    class _GaSession(_Session):
        async def execute(self, statement):
            result = _Result(self.configs)
            if "general_assistant" in str(statement):
                result.scalar_one_or_none = lambda: ga
            return result

    db = _GaSession(platform.configs)
    answer = asyncio.run(settings_api.media_models_in_use(user=SimpleNamespace(id=None, email=None), db=db)).model_dump()
    assert answer["chat"]["model"] == "claude-x"
    assert answer["states"]["chat"] == "automatic"


def test_a_marked_fallback_left_unused_is_not_reported_missing(platform):
    platform.add(_Gateway({"fallback": "chat-marked"}), _config())
    # platform_fallback_for answers none: the marked model is the one already in use.
    assert "fallback" not in _answer(platform)["states"]
