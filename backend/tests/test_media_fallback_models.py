"""The fallback model of image, speech and music generation (#3020).

Synthetic model names only. What is proven:

* ``is_fallback_failure``: no HTTP answer, a server error, a rate limit, a
  quota, a model not served fall back; a refused request (400, 422) does not;
* ``configured`` reads each kind's fallback, none when unset;
* ``resolve_fallback``: none set keeps the failure (``None``); the model that
  failed is never its own fallback; one that cannot be resolved is skipped;
  the speech fallback carries its own voice, never the failed model's;
* ``speak_with_fallback`` speaks on the fallback when the default raises, and
  raises the default's failure when no fallback is set or the request was refused;
* music: ``generate_with_fallback`` composes on the fallback and says so;
* a render's narration: ``voice_check.model_unavailable`` only when the model
  served no take at all, never when a take was spoken and heard wrong;
* Settings: the default refused as its own fallback, a model the provider does
  not list refused, "" clears the fallback and its voice.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import media_fallback_settings
from app.llm import media_fallback, router
from app.llm.media_fallback import IMAGE, MUSIC, SPEECH, FallbackChoice
from app.llm.music import MusicRequest, MusicResult
from app.services.video_studio import music, voice_check

PROVIDER_A = uuid.UUID("00000000-0000-0000-0000-00000000a020")
PROVIDER_B = uuid.UUID("00000000-0000-0000-0000-00000000b020")


class _HttpError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status_code = status


def _settings(**fields):
    base = {
        "image_model": "image-a",
        "image_provider_id": PROVIDER_A,
        "speech_model": "speech-a",
        "speech_provider_id": PROVIDER_A,
        "music_model": "music-a",
        "music_provider_id": PROVIDER_A,
    }
    for kind in media_fallback.KINDS:
        base[f"{kind}_fallback_model"] = None
        base[f"{kind}_fallback_provider_id"] = None
    base["speech_fallback_voice"] = None
    base.update(fields)
    return SimpleNamespace(**base)


@pytest.fixture
def platform(monkeypatch):
    settings = _settings()

    async def platform_settings(_db):
        return settings

    monkeypatch.setattr(router, "_get_platform_settings", platform_settings)
    return settings


@pytest.mark.parametrize("status", [404, 410, 429, 402, 500, 502, 503])
def test_a_model_or_provider_failure_falls_back(status):
    assert media_fallback.is_fallback_failure(_HttpError(status))


@pytest.mark.parametrize("status", [400, 401, 403, 413, 422])
def test_a_refused_request_does_not_fall_back(status):
    assert not media_fallback.is_fallback_failure(_HttpError(status))


def test_no_http_answer_falls_back():
    assert media_fallback.is_fallback_failure(ConnectionError("provider down"))
    assert media_fallback.is_fallback_failure(TimeoutError())
    assert not media_fallback.is_fallback_failure(TypeError("a bug of ours"))


def test_configured_reads_each_kind():
    ps = _settings(
        image_fallback_model=" image-b ",
        image_fallback_provider_id=PROVIDER_B,
        speech_fallback_model="speech-b",
        speech_fallback_provider_id=PROVIDER_B,
        speech_fallback_voice="Brian",
    )
    assert media_fallback.configured(ps, IMAGE) == FallbackChoice(IMAGE, "image-b", str(PROVIDER_B))
    assert media_fallback.configured(ps, SPEECH) == FallbackChoice(SPEECH, "speech-b", str(PROVIDER_B), "Brian")
    assert media_fallback.configured(ps, MUSIC) is None
    assert media_fallback.configured(None, IMAGE) is None


def test_no_fallback_set_keeps_the_failure(platform):
    found = asyncio.run(media_fallback.resolve_fallback(None, IMAGE, user_id=None, failed_model="image-a"))
    assert found is None


def test_the_failed_model_is_never_its_own_fallback(platform):
    platform.image_fallback_model, platform.image_fallback_provider_id = "image-a", PROVIDER_A
    found = asyncio.run(
        media_fallback.resolve_fallback(
            None, IMAGE, user_id=None, failed_model="image-a", failed_provider_id=PROVIDER_A
        )
    )
    assert found is None


def test_a_fallback_that_cannot_be_resolved_is_skipped(platform, monkeypatch, caplog):
    platform.image_fallback_model, platform.image_fallback_provider_id = "image-b", PROVIDER_B

    async def gone(*_args, **_kwargs):
        raise ValueError("The image fallback's provider is no longer configured.")

    monkeypatch.setattr(router, "get_image_fallback_provider", gone)
    found = asyncio.run(media_fallback.resolve_fallback(None, IMAGE, user_id=None, failed_model="image-a"))
    assert found is None
    assert "fallback image-b skipped" in caplog.text


def test_the_image_fallback_serves(platform, monkeypatch):
    platform.image_fallback_model, platform.image_fallback_provider_id = "image-b", PROVIDER_B
    drawn = object()

    async def fallback(_db, *, user_id, provider_id, model):
        assert provider_id == str(PROVIDER_B)
        return drawn, model

    monkeypatch.setattr(router, "get_image_fallback_provider", fallback)
    choice, target = asyncio.run(media_fallback.resolve_fallback(None, IMAGE, user_id=None, failed_model="image-a"))
    assert choice.model == "image-b" and target == (drawn, "image-b")


@dataclass
class _Request:
    model: str
    text: str
    voice: str | None


class _SpeechProvider:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure, self.heard = failure, []

    async def synthesize_speech(self, request):
        self.heard.append(request)
        if self.failure is not None:
            raise self.failure
        return SimpleNamespace(audio=b"ok", mime="audio/mpeg")


def _speech_target(provider, model, voice, config_id):
    return router.SpeechTarget(provider=provider, model=model, config=SimpleNamespace(id=config_id), voice=voice)


def test_speech_falls_back_with_the_fallback_voice(platform, monkeypatch):
    platform.speech_fallback_model, platform.speech_fallback_provider_id = "speech-b", PROVIDER_B
    platform.speech_fallback_voice = "Brian"
    failing, spare = _SpeechProvider(_HttpError(503)), _SpeechProvider()

    async def speech_provider(_db, *, user_id, provider_id, model):
        return _speech_target(spare, model, "Sarah", provider_id)

    monkeypatch.setattr(router, "get_speech_provider", speech_provider)
    default = _speech_target(failing, "speech-a", "onyx", PROVIDER_A)
    _result, spoke = asyncio.run(
        media_fallback.speak_with_fallback(None, default, _Request("speech-a", "hello", "onyx"), user_id=None)
    )
    assert spoke.model == "speech-b"
    assert spare.heard == [_Request("speech-b", "hello", "Brian")]


def test_speech_without_a_fallback_raises_the_default_failure(platform):
    default = _speech_target(_SpeechProvider(_HttpError(503)), "speech-a", None, PROVIDER_A)
    with pytest.raises(_HttpError):
        asyncio.run(media_fallback.speak_with_fallback(None, default, _Request("speech-a", "x", None), user_id=None))


def test_a_refused_speech_request_never_falls_back(platform, monkeypatch):
    platform.speech_fallback_model, platform.speech_fallback_provider_id = "speech-b", PROVIDER_B

    async def never(*_args, **_kwargs):
        raise AssertionError("the fallback must not be asked")

    monkeypatch.setattr(router, "get_speech_provider", never)
    default = _speech_target(_SpeechProvider(_HttpError(400)), "speech-a", None, PROVIDER_A)
    with pytest.raises(_HttpError):
        asyncio.run(media_fallback.speak_with_fallback(None, default, _Request("speech-a", "x", None), user_id=None))


class _MusicProvider:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure

    async def generate_music(self, request):
        if self.failure is not None:
            raise self.failure
        return MusicResult(b"audio", "audio/mpeg")


class _Session:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *_exc):
        return False


def test_music_falls_back_and_says_so(platform, monkeypatch):
    platform.music_fallback_model, platform.music_fallback_provider_id = "music-b", PROVIDER_B

    async def music_provider(_db, *, user_id, provider_id, model):
        return _MusicProvider(), model, SimpleNamespace(id=provider_id, provider="provider-b")

    monkeypatch.setattr(router, "get_music_provider", music_provider)
    monkeypatch.setattr("app.core.database.async_session", _Session)
    failing = _MusicProvider(_HttpError(404))
    request = MusicRequest(model="music-a", prompt="calm")
    made, served = asyncio.run(music.generate_with_fallback(failing, request, user_id=None))
    assert served == "music-b"
    assert any("made on fallback music-b (music-a unavailable)" in note for note in made.notes)
    # The fallback's provider travels with its model, never the failed provider's config.
    assert made.served_provider_id == str(PROVIDER_B)
    assert made.served_provider == "provider-b"


def test_narration_falls_back_only_when_the_model_served_nothing():
    unavailable = SimpleNamespace(
        status=voice_check.FAILED,
        path=None,
        attempts=[SimpleNamespace(model_unavailable=True), SimpleNamespace(model_unavailable=True)],
    )
    heard_wrong = SimpleNamespace(
        status=voice_check.FAILED,
        path=None,
        attempts=[SimpleNamespace(model_unavailable=True), SimpleNamespace(model_unavailable=False)],
    )
    assert voice_check.model_unavailable(unavailable)
    assert not voice_check.model_unavailable(heard_wrong)
    assert not voice_check.model_unavailable(SimpleNamespace(status=voice_check.PASSED, path="x", attempts=[]))


class _Body(SimpleNamespace):
    @property
    def model_fields_set(self):
        return set(vars(self))


def _listing(monkeypatch, models):
    async def listed(_db, _kind, _provider_id):
        return models

    monkeypatch.setattr(media_fallback_settings, "_listed_models", listed)


def test_settings_refuse_the_default_as_its_own_fallback(monkeypatch):
    _listing(monkeypatch, ["image-a", "image-b"])
    ps = _settings()
    body = _Body(image_fallback_model="image-a", image_fallback_provider_id=str(PROVIDER_A))
    with pytest.raises(HTTPException) as refused:
        asyncio.run(media_fallback_settings.apply_media_fallbacks(None, ps, body, user_id=None))
    assert refused.value.status_code == 422
    assert refused.value.detail["code"] == "fallback_is_default"
    assert refused.value.detail["field"] == "image_fallback_model"
    assert refused.value.detail["model"] == "image-a"
    assert "is the default image model" in refused.value.detail["message"]
    assert ps.image_fallback_model is None


def test_settings_refuse_a_model_the_provider_does_not_list(monkeypatch):
    _listing(monkeypatch, ["music-b"])
    ps = _settings()
    body = _Body(music_fallback_model="music-x", music_fallback_provider_id=str(PROVIDER_B))
    with pytest.raises(HTTPException) as refused:
        asyncio.run(media_fallback_settings.apply_media_fallbacks(None, ps, body, user_id=None))
    assert refused.value.detail["code"] == "fallback_not_listed"
    assert (refused.value.detail["kind"], refused.value.detail["model"]) == ("music", "music-x")
    assert "not a music model" in refused.value.detail["message"]


def test_settings_refusals_carry_a_code_settings_can_translate(monkeypatch):
    _listing(monkeypatch, ["speech-b"])
    body = _Body(speech_fallback_model="speech-b", speech_fallback_provider_id="not-a-uuid")
    with pytest.raises(HTTPException) as refused:
        asyncio.run(media_fallback_settings.apply_media_fallbacks(None, _settings(), body, user_id=None))
    assert refused.value.detail["code"] == "fallback_provider_invalid"
    assert refused.value.detail["code"] in media_fallback_settings.REFUSAL_CODES
    with pytest.raises(ValueError):
        media_fallback_settings._refused("made_up", "image", "x")


def test_settings_save_and_clear_a_speech_fallback(monkeypatch):
    _listing(monkeypatch, ["speech-b"])
    ps = _settings()
    body = _Body(
        speech_fallback_model="speech-b", speech_fallback_provider_id=str(PROVIDER_B), speech_fallback_voice="Brian"
    )
    asyncio.run(media_fallback_settings.apply_media_fallbacks(None, ps, body, user_id=None))
    assert (ps.speech_fallback_model, ps.speech_fallback_provider_id, ps.speech_fallback_voice) == (
        "speech-b",
        PROVIDER_B,
        "Brian",
    )
    fields = media_fallback_settings.media_fallback_fields(ps)
    assert fields["speech_fallback_provider_id"] == str(PROVIDER_B) and fields["image_fallback_model"] is None
    asyncio.run(media_fallback_settings.apply_media_fallbacks(None, ps, _Body(speech_fallback_model=""), user_id=None))
    assert (ps.speech_fallback_model, ps.speech_fallback_provider_id, ps.speech_fallback_voice) == (None, None, None)
