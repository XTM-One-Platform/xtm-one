"""A speech model that ignores the speed it is asked is time-stretched instead (#3402).

- ``eleven_v4`` ignores ``voice_settings.speed`` (7.2 s at 0.7, 7.5 s at 1.0, 7.4 s at 1.3 on one line): the
  direct ElevenLabs provider and the gateway both say so (``speech_takes_speed``), every other model keeps
  applying it.
- A take of such a model is asked at speed 1 and time-stretched after synthesis, pitch kept (``atempo``), under a
  cache digest of its own; a model that applies the speed is sent it as before, nothing stretched.
- The ``Voice-over:`` line says the speed is applied by time-stretching.
- The pace finding names a speed fix only while the speed can still move that way.
"""

import asyncio
import uuid
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.llm.elevenlabs_provider import ElevenLabsProvider, ignores_speed
from app.llm.gateway_provider import FiligranGatewayProvider
from app.llm.router import SpeechTarget
from app.llm.speech import SpeechResult
from app.services.video_studio import encoder, mix_check, voice


@pytest.mark.parametrize(
    ("model", "ignored"),
    [
        ("eleven_v4", True),
        ("eleven_v4_preview", True),
        ("elevenlabs/eleven_v4", True),
        ("eleven_multilingual_v2", False),
        ("eleven_flash_v2_5", False),
        ("eleven_v3", False),
        ("gpt-4o-mini-tts", False),
    ],
)
def test_only_the_v4_family_ignores_the_speed(model, ignored):
    assert ignores_speed(model) is ignored
    assert ElevenLabsProvider("key").speech_takes_speed(model) is (not ignored)


def test_the_gateway_says_so_for_an_elevenlabs_model_only():
    provider = FiligranGatewayProvider.__new__(FiligranGatewayProvider)
    provider._target = None
    provider._owner_cache = {}
    assert provider.speech_takes_speed("eleven_v4") is False
    assert provider.speech_takes_speed("eleven_multilingual_v2") is True
    assert provider.speech_takes_speed("gpt-4o-mini-tts") is True


class _Provider:
    """A speech provider; *takes_speed* None is one written before #3402, without ``speech_takes_speed``."""

    def __init__(self, takes_speed: bool | None):
        self._takes = takes_speed
        self.asked: list = []

    def __getattr__(self, name):
        if name == "speech_takes_speed" and self._takes is not None:
            return lambda _model: self._takes
        raise AttributeError(name)

    def speech_pronunciation(self, _model):
        from app.llm.speech import PronunciationSupport

        return PronunciationSupport()

    def speech_takes_language(self, _model):
        return False

    async def synthesize_speech(self, request):
        self.asked.append(request)
        return SpeechResult(b"RIFF", "audio/wav", request.voice or "v")


def _target(model: str, takes_speed: bool | None) -> SpeechTarget:
    return SpeechTarget(
        provider=_Provider(takes_speed),
        model=model,
        config=SimpleNamespace(id=uuid.uuid4(), provider="elevenlabs", display_name="ElevenLabs"),
        voice="v-rachel",
    )


def _say(monkeypatch, target, speed: float) -> list:
    tempos: list = []

    async def condition_voice(raw, out, **kwargs):
        tempos.append(kwargs.get("tempo", 1.0))
        Path(out).write_bytes(Path(raw).read_bytes())

    async def no_lexicon(_target, _rules):
        return ""

    monkeypatch.setattr(encoder, "condition_voice", condition_voice)
    monkeypatch.setattr(voice, "provider_lexicon", no_lexicon)
    asked = voice._request(
        target,
        text="Every alert, in context.",
        voice=None,
        style=None,
        speed=speed,
        previous_text=None,
        next_text=None,
        lexicon=voice.lexicon_of(SimpleNamespace(pronunciations=())),
        level="",
    )
    import tempfile

    with tempfile.TemporaryDirectory() as work:
        asyncio.run(voice._say(target, asked, None, str(Path(work) / "out.wav")))
    return tempos


def test_a_speedless_model_is_asked_at_speed_1_and_its_take_stretched(monkeypatch):
    target = _target("eleven_v4", takes_speed=False)
    assert _say(monkeypatch, target, 0.7) == [0.7]
    assert target.provider.asked[-1].speed == 1.0
    assert _say(monkeypatch, target, 1.3) == [1.3]
    assert target.provider.asked[-1].speed == 1.0
    # At speed 1 nothing is stretched.
    assert _say(monkeypatch, target, 1.0) == [1.0]


@pytest.mark.parametrize("takes_speed", [True, None])
def test_a_model_that_applies_the_speed_is_sent_it_and_never_stretched(monkeypatch, takes_speed):
    target = _target("eleven_multilingual_v2", takes_speed=takes_speed)
    assert _say(monkeypatch, target, 0.7) == [1.0]
    assert target.provider.asked[-1].speed == 0.7


def test_a_stretched_take_has_its_own_cache_digest_and_an_unstretched_one_keeps_its_own():
    line = voice.Line("s1", "Every alert, in context.", None, None, speed=0.8)
    voiceover = SimpleNamespace(voice=None, style=None, speed=1.0, pronunciations=())
    speedless, applied = _target("eleven_v4", False), _target("eleven_v4", True)
    applied.config.id = speedless.config.id
    assert voice.digest_of(speedless, line, voiceover) != voice.digest_of(applied, line, voiceover)
    assert voice.text_digest_of(speedless, line, voiceover) != voice.text_digest_of(applied, line, voiceover)
    at_one = voice.Line("s1", "Every alert, in context.", None, None, speed=1.0)
    assert voice.digest_of(speedless, at_one, voiceover) == voice.digest_of(applied, at_one, voiceover)


def _wav(path: Path, seconds: float, rate: int = 24000) -> None:
    import math
    import struct

    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        frames = b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * 220 * i / rate) * (0.6 + 0.4 * math.sin(i / 900))))
            for i in range(int(seconds * rate))
        )
        out.writeframes(frames)


@pytest.mark.skipif(not encoder.encoder_available(), reason="ffmpeg is not installed here")
def test_a_take_stretched_at_0_7_and_1_3_differs_by_a_quarter_or_more(tmp_path):
    raw = tmp_path / "raw.wav"
    _wav(raw, 6.0)
    lengths = {}
    for tempo in (0.7, 1.0, 1.3):
        out = tmp_path / f"out-{tempo}.wav"
        asyncio.run(encoder.condition_voice(str(raw), str(out), tempo=tempo))
        lengths[tempo] = asyncio.run(encoder.probe(str(out))).duration
    assert lengths[0.7] >= lengths[1.0] * 1.25
    assert lengths[1.3] <= lengths[1.0] * 0.8


def test_the_voice_over_line_says_the_speed_is_time_stretched(monkeypatch):
    from app.services.video_studio.spec import parse_video_spec

    target = _target("eleven_v4", False)

    async def resolve(_db, _user_id, _voiceover):
        return target

    monkeypatch.setattr(voice, "resolve", resolve)
    spec = parse_video_spec(
        {"title": "Demo", "scenes": [{"id": "s1", "type": "title", "title": "Hi", "narration": "Every alert."}]}
    )
    line = asyncio.run(voice.describe(object(), uuid.uuid4(), spec))
    assert "eleven_v4 ignores the speed it is asked" in line and "time-stretching" in line
    monkeypatch.setattr(target.provider, "_takes", True)
    assert "ignores the speed" not in asyncio.run(voice.describe(object(), uuid.uuid4(), spec))


@pytest.mark.parametrize(
    ("slow", "speed", "names_speed"),
    [(True, 1.0, True), (True, 1.3, False), (False, 1.0, True), (False, 0.7, False)],
)
def test_the_pace_fix_names_a_speed_only_while_the_speed_can_move(slow, speed, names_speed):
    fix = mix_check._pace_fix(slow, "the cue", speed)
    assert ("narration_speed" in fix) is names_speed
    assert fix.startswith("tighten the cue" if slow else "shorten the cue")
