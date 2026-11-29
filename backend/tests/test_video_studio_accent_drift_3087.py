"""Narration accent drift (issue #3087): voiceprint drift, language heard, language pinning, save advisories."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from app.llm.elevenlabs_provider import ElevenLabsProvider
from app.llm.speech import SpeechRequest
from app.services.video_studio import perceptual, quality, voice

RATE = 24000


def _voice(f0: float = 140.0, *, formant: float = 700.0, seconds: float = 2.0) -> np.ndarray:
    """A voiced signal: harmonics of *f0* shaped by one formant around *formant* Hz, with a syllable envelope."""
    t = np.arange(int(RATE * seconds)) / RATE
    out = np.zeros_like(t)
    for k in range(1, 40):
        f = f0 * k
        if f > 7000:
            break
        gain = 1.0 / k + 1.5 * np.exp(-(((f - formant) / 250.0) ** 2))
        out += gain * np.sin(2 * np.pi * f * t)
    out *= 0.6 + 0.4 * np.sin(2 * np.pi * 4 * t)
    return out / np.abs(out).max() * 0.8


def test_voiceprint_is_loudness_free_and_unreadable_is_none() -> None:
    loud = perceptual.voiceprint(_voice(), RATE)
    quiet = perceptual.voiceprint(_voice() * 0.1, RATE)
    assert loud is not None and quiet is not None
    assert perceptual._distance(loud, quiet) < 1e-3  # the 4-decimal rounding alone
    assert perceptual.voiceprint(np.zeros(RATE), RATE) is None
    assert perceptual.voiceprint(_voice(), 8000) is None


def test_clean_narrations_raise_no_drift() -> None:
    prints = {f"s{i}": perceptual.voiceprint(_voice(f0=138 + i, formant=700 + 10 * i), RATE) for i in range(6)}
    assert perceptual.accent_drift(prints) == {}


def test_a_narration_in_another_accent_drifts() -> None:
    prints = {f"s{i}": perceptual.voiceprint(_voice(f0=138 + i, formant=700 + 10 * i), RATE) for i in range(5)}
    prints["barn-mission"] = perceptual.voiceprint(_voice(f0=190, formant=2400), RATE)
    drifted = perceptual.accent_drift(prints)
    assert set(drifted) == {"barn-mission"}


def test_too_few_narrations_have_no_median() -> None:
    prints = {"a": perceptual.voiceprint(_voice(), RATE), "b": perceptual.voiceprint(_voice(formant=2400), RATE)}
    assert perceptual.accent_drift(prints) == {}


def _spec(narrations: dict[str, str], **voiceover) -> SimpleNamespace:
    scenes = [SimpleNamespace(id=sid, narration=text, narration_speed=None) for sid, text in narrations.items()]
    over = {"enabled": True, "voice": "George", "language": None, "accent": None, "model": "eleven_v4", "speed": 1.0}
    over.update(voiceover)
    return SimpleNamespace(scenes=scenes, voiceover=SimpleNamespace(**over))


ENGLISH = {
    "intro": "This is the story of a team that ships what it promises to the people who trust it.",
    "barn-mission": "At the RSA Conference, Hélène Dupré showed the platform to the room.",
    "normandy-run": "And from there, the whole of the market came to see what we can do for them.",
}


def test_narration_language_is_read_from_english_text_or_named() -> None:
    assert voice.narration_language(_spec(ENGLISH)) == "en"
    assert voice.narration_language(_spec(ENGLISH, language="FR")) == "fr"
    assert voice.narration_language(_spec({"a": "Bonjour à tous, voici la plateforme."})) is None
    lines = voice.lines_of(_spec(ENGLISH))
    assert {line.language for line in lines} == {"en"}


class _Target(SimpleNamespace):
    pass


def _target(takes: bool) -> _Target:
    provider = SimpleNamespace(speech_takes_language=lambda model: takes)
    return _Target(provider=provider, model="eleven_v4", config=SimpleNamespace(provider="elevenlabs", id="cfg"))


def test_language_is_pinned_only_on_a_model_that_takes_one() -> None:
    assert voice.pinned_language(_target(True), "en") == "en"
    assert voice.pinned_language(_target(False), "en") is None
    assert voice.pinned_language(_target(True), None) is None


def test_elevenlabs_multilingual_models_take_language_code() -> None:
    provider = ElevenLabsProvider.__new__(ElevenLabsProvider)
    assert provider.speech_takes_language("eleven_v4")
    assert provider.speech_takes_language("eleven_multilingual_v2")
    assert not provider.speech_takes_language("eleven_monolingual_v1")
    assert SpeechRequest(model="eleven_v4", text="x").language is None


def _facts(voices: dict, *, lexicon=None, voice_accent=None, template=None) -> SimpleNamespace:
    return SimpleNamespace(voices=voices, lexicon=lexicon, voice_accent=voice_accent, template=template)


def _scenes(spec) -> tuple[SimpleNamespace, dict]:
    planned = [{"id": s.id, "start": 10.0 * i} for i, s in enumerate(spec.scenes)]
    return SimpleNamespace(planned=planned), {s["id"]: i for i, s in enumerate(planned)}


def test_drift_finding_names_the_scene_and_its_time() -> None:
    spec = _spec(ENGLISH)
    base = {sid: (list(perceptual.voiceprint(_voice(f0=140 + i), RATE)), "en") for i, sid in enumerate(ENGLISH)}
    base["x1"] = (list(perceptual.voiceprint(_voice(f0=141), RATE)), "en")
    base["barn-mission"] = (list(perceptual.voiceprint(_voice(f0=190, formant=2400), RATE)), "en")
    spec.scenes.append(SimpleNamespace(id="x1", narration="One more line that we say.", narration_speed=None))
    scenes, planned_at = _scenes(spec)
    found = quality._accent_drifts(spec, _facts(base), scenes, planned_at)
    assert [sid for sid, _ in found] == ["barn-mission"]
    assert "0:10" in found[0][1] and "another accent" in found[0][1]


def test_narration_heard_in_another_language_is_a_drift() -> None:
    spec = _spec(ENGLISH)
    heard = {"intro": (None, "en"), "barn-mission": (None, "fr"), "normandy-run": (None, "en")}
    scenes, planned_at = _scenes(spec)
    found = quality._accent_drifts(spec, _facts(heard), scenes, planned_at)
    assert [sid for sid, _ in found] == ["barn-mission"]
    assert "heard in fr" in found[0][1]


def test_heard_language_names_are_compared_as_iso_codes() -> None:
    # The speech-to-text writes ``english``, the voice-over ``en``: an English video raises nothing (review on #3089).
    spec = _spec(ENGLISH)
    scenes, planned_at = _scenes(spec)
    heard = {sid: (None, "english") for sid in ENGLISH}
    assert quality._accent_drifts(spec, _facts(heard), scenes, planned_at) == []
    spec.voiceover.language = "en"
    assert quality._accent_drifts(spec, _facts(heard), scenes, planned_at) == []
    heard["barn-mission"] = (None, "french")
    found = quality._accent_drifts(spec, _facts(heard), scenes, planned_at)
    assert [sid for sid, _ in found] == ["barn-mission"]
    assert "heard in french" in found[0][1]
    # A name no code is known for is never compared.
    heard["barn-mission"] = (None, "klingon")
    assert quality._accent_drifts(spec, _facts(heard), scenes, planned_at) == []


@pytest.mark.parametrize(
    ("language", "code"),
    [("english", "en"), ("French", "fr"), ("en", "en"), ("FR", "fr"), ("klingon", None), (None, None), ("", None)],
)
def test_language_code(language: str | None, code: str | None) -> None:
    assert voice.language_code(language) == code


def test_clean_video_raises_nothing() -> None:
    spec = _spec(ENGLISH)
    heard = {sid: (list(perceptual.voiceprint(_voice(f0=140 + i), RATE)), "en") for i, sid in enumerate(ENGLISH)}
    scenes, planned_at = _scenes(spec)
    assert quality._accent_drifts(spec, _facts(heard), scenes, planned_at) == []
    assert quality._accent_drifts(spec, _facts({}), scenes, planned_at) == []


def test_save_advisories_voice_accent_and_foreign_words() -> None:
    from app.services.video_studio.lexicon import Lexicon

    spec = _spec(ENGLISH, accent="american")
    found = quality._accent_advisories(spec, _facts({}, lexicon=Lexicon(), voice_accent="british"))
    assert any("british" in why and sid == "intro" for sid, why in found)
    assert any(sid == "barn-mission" and "Hélène" in why for sid, why in found)
    clean = _spec({k: v for k, v in ENGLISH.items() if k != "barn-mission"}, accent="british")
    assert quality._accent_advisories(clean, _facts({}, lexicon=Lexicon(), voice_accent="british")) == []


@pytest.mark.parametrize(
    ("description", "accent"),
    [("british, male, middle aged", "british"), ("American, warm", "american"), ("deep, calm", None), ("", None)],
)
def test_voice_accent_from_catalogue(description: str, accent: str | None) -> None:
    assert quality.voice_accent(description) == accent


def test_quality_report_version_and_kind() -> None:
    assert quality.QUALITY_REPORT_VERSION >= 61
    assert "accent_drift" in set(quality.FindingKind.__args__)  # type: ignore[attr-defined]
