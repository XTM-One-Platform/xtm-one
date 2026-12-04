"""#3627: with no image or speech fallback set, the AI Gateway's marked one serves.

A gateway-only install had no media fallback unless an admin set one, while
chat already used the gateway's marked fallback (#2596).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from app.api.v1 import settings as settings_api
from app.llm import media_fallback, router
from app.llm.media_fallback import IMAGE, MUSIC

GATEWAY = "filigran_gateway"
SET_ID = uuid.UUID("00000000-0000-0000-0000-00000000b627")


class _Gateway:
    provider_name = GATEWAY

    def __init__(self, marks: dict[str, str]):
        self.marks = marks
        self.asked: list[str] = []
        self.heard: list = []

    async def marked_default_model(self, kind: str) -> str | None:
        self.asked.append(kind)
        return self.marks.get(kind)

    async def synthesize_speech(self, request):
        self.heard.append(request)
        return SimpleNamespace(audio=b"ok", mime="audio/mpeg")


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _Session:
    def __init__(self, configs):
        self.configs = configs

    async def execute(self, _statement):
        return _Result(self.configs)


def _settings(**fields):
    base = {"image_provider_id": None, "speech_provider_id": None, "speech_model": None, "speech_voice": None}
    for kind in media_fallback.KINDS:
        base[f"{kind}_fallback_model"] = None
        base[f"{kind}_fallback_provider_id"] = None
    base["speech_fallback_voice"] = None
    base.update(fields)
    return SimpleNamespace(**base)


@pytest.fixture
def gateway(monkeypatch):
    provider = _Gateway({"image_fallback": "image-marked", "speech_fallback": "speech-marked"})
    config = SimpleNamespace(id=uuid.uuid4(), provider=GATEWAY, display_name=None)
    ps = _settings()

    async def _cached(_config):
        return provider

    async def _ps(_db):
        return ps

    async def _routing(_db, _user_id, configs):
        return SimpleNamespace(team_first=list(configs))

    monkeypatch.setattr(router, "_cached_provider", _cached)
    monkeypatch.setattr(router, "_get_platform_settings", _ps)
    monkeypatch.setattr(router, "provider_routing", _routing)
    return SimpleNamespace(provider=provider, config=config, ps=ps, db=_Session([config]))


def test_the_marked_image_fallback_serves_when_none_is_set(gateway, monkeypatch):
    async def image_fallback(_db, *, user_id, provider_id, model):
        assert provider_id == str(gateway.config.id)
        return gateway.provider, model

    monkeypatch.setattr(router, "get_image_fallback_provider", image_fallback)
    choice, target = asyncio.run(
        media_fallback.resolve_fallback(gateway.db, IMAGE, user_id=None, failed_model="image-a")
    )
    assert choice.model == "image-marked"
    assert target == (gateway.provider, "image-marked")
    assert gateway.provider.asked == ["image_fallback"]


def test_a_fallback_set_in_settings_wins(gateway):
    gateway.ps.image_fallback_model, gateway.ps.image_fallback_provider_id = "image-set", SET_ID
    choice = asyncio.run(media_fallback.choice_for(gateway.db, IMAGE, user_id=None))
    assert choice.model == "image-set"
    assert gateway.provider.asked == []


def test_the_marked_model_is_no_fallback_for_itself(gateway):
    found = asyncio.run(
        media_fallback.resolve_fallback(
            gateway.db, IMAGE, user_id=None, failed_model="image-marked", failed_provider_id=gateway.config.id
        )
    )
    assert found is None


def test_music_reads_no_mark(gateway):
    assert asyncio.run(media_fallback.choice_for(gateway.db, MUSIC, user_id=None)) is None
    assert gateway.provider.asked == []


def test_a_gateway_that_cannot_be_read_marks_none(gateway, monkeypatch):
    async def _unreadable(_config):
        raise RuntimeError("The secret could not be read from its vault")

    monkeypatch.setattr(router, "_cached_provider", _unreadable)
    assert asyncio.run(media_fallback.choice_for(gateway.db, IMAGE, user_id=None)) is None


@dataclass
class _Request:
    model: str
    text: str
    voice: str | None


class _Failing:
    async def synthesize_speech(self, request):
        raise ConnectionError("provider down")


def test_the_marked_speech_fallback_speaks_with_its_own_default_voice(gateway):
    gateway.ps.speech_voice = "onyx"
    default = router.SpeechTarget(
        provider=_Failing(), model="speech-a", config=SimpleNamespace(id=uuid.uuid4()), voice="onyx"
    )
    _result, spoke = asyncio.run(
        media_fallback.speak_with_fallback(gateway.db, default, _Request("speech-a", "hello", "onyx"), user_id=None)
    )
    assert spoke.model == "speech-marked"
    assert gateway.provider.heard == [_Request("speech-marked", "hello", None)]


def test_settings_names_the_marked_fallbacks(gateway, monkeypatch):
    async def _ai(_db):
        return True

    async def _none(*_a, **_kw):
        raise ValueError("none")

    async def _no_chat_fallback(*_a, **_kw):
        return None, None

    monkeypatch.setattr("app.services.ai_state.is_ai_enabled", _ai)
    monkeypatch.setattr(router, "get_image_provider", _none)
    monkeypatch.setattr(router, "get_speech_provider", _none)
    monkeypatch.setattr(router, "platform_fallback_for", _no_chat_fallback)
    user = SimpleNamespace(id=uuid.uuid4())

    answer = asyncio.run(settings_api.media_models_in_use(user=user, db=gateway.db)).model_dump()

    for kind, model in (("image_fallback", "image-marked"), ("speech_fallback", "speech-marked")):
        assert answer[kind]["model"] == model
        assert answer[kind]["provider"] == GATEWAY
        assert answer[kind]["provider_id"] == str(gateway.config.id)


def test_settings_names_no_marked_fallback_when_one_is_set(gateway, monkeypatch):
    gateway.ps.image_fallback_model, gateway.ps.image_fallback_provider_id = "image-set", SET_ID

    async def _ai(_db):
        return True

    async def _none(*_a, **_kw):
        raise ValueError("none")

    monkeypatch.setattr("app.services.ai_state.is_ai_enabled", _ai)
    monkeypatch.setattr(router, "get_image_provider", _none)
    monkeypatch.setattr(router, "get_speech_provider", _none)
    answer = asyncio.run(settings_api.media_models_in_use(user=SimpleNamespace(id=None), db=gateway.db)).model_dump()
    assert answer["image_fallback"] is None
    assert answer["speech_fallback"]["model"] == "speech-marked"


def test_settings_names_no_marked_fallback_that_is_the_default_in_use(gateway, monkeypatch):
    async def _ai(_db):
        return True

    async def _marked_image(_db, *, user_id=None):
        return gateway.provider, "image-marked"

    async def _none(*_a, **_kw):
        raise ValueError("none")

    gateway.provider.provider_config_id = gateway.config.id
    monkeypatch.setattr("app.services.ai_state.is_ai_enabled", _ai)
    monkeypatch.setattr(router, "get_image_provider", _marked_image)
    monkeypatch.setattr(router, "get_speech_provider", _none)
    answer = asyncio.run(settings_api.media_models_in_use(user=SimpleNamespace(id=None), db=gateway.db)).model_dump()
    assert answer["image"]["model"] == "image-marked"
    assert answer["image_fallback"] is None


def test_a_gateway_that_cannot_be_read_does_not_hide_the_next(gateway, monkeypatch):
    broken = SimpleNamespace(id=uuid.uuid4(), provider=GATEWAY, display_name=None)
    gateway.db.configs.insert(0, broken)

    async def _cached(config):
        if config is broken:
            raise RuntimeError("The secret could not be read from its vault")
        return gateway.provider

    monkeypatch.setattr(router, "_cached_provider", _cached)
    choice = asyncio.run(media_fallback.choice_for(gateway.db, IMAGE, user_id=None))
    assert choice is not None and choice.provider_id == str(gateway.config.id)


def test_settings_hides_the_marked_fallback_runtime_would_skip(gateway, monkeypatch):
    """An in-use default with no provider id is the same model to ``media_fallback.same_model``."""

    async def _ai(_db):
        return True

    async def _no_config_image(_db, *, user_id=None):
        return SimpleNamespace(provider_name=GATEWAY), "image-marked"

    async def _none(*_a, **_kw):
        raise ValueError("none")

    monkeypatch.setattr("app.services.ai_state.is_ai_enabled", _ai)
    monkeypatch.setattr(router, "get_image_provider", _no_config_image)
    monkeypatch.setattr(router, "get_speech_provider", _none)
    answer = asyncio.run(settings_api.media_models_in_use(user=SimpleNamespace(id=None), db=gateway.db)).model_dump()
    assert answer["image"]["provider_id"] is None
    assert answer["image_fallback"] is None
