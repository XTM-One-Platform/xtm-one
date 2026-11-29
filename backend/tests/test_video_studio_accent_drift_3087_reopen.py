"""Narration accent drift, issue #3087 reopened: short narrations, a fix that changes the take, the fact line."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from app.services.video_studio import perceptual, quality, voice

RATE = 24000


def _voice(f0: float = 140.0, *, formant: float = 700.0, seconds: float = 2.0) -> np.ndarray:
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


def _tight_prints() -> dict:
    """Five narrations of one voice, nearly identical: the spread is tiny, so the spread rule flags a small move."""
    return {f"s{i}": list(perceptual.voiceprint(_voice(f0=140 + 0.2 * i), RATE)) for i in range(5)}


def _short_mover() -> list:
    """A narration that moved under the absolute ceiling but past the spread of a tight video (a short take): about
    0.27 from the median, between the floor and the ceiling the voiceprint is judged by (issue #3107)."""
    return list(perceptual.voiceprint(_voice(f0=150, formant=900), RATE))


def test_spread_rule_alone_flags_a_short_narration_without_durations() -> None:
    prints = {**_tight_prints(), "normandy-run": _short_mover()}
    drifted = perceptual.accent_drift(prints)
    assert "normandy-run" in drifted
    assert drifted["normandy-run"] <= perceptual.MAX_PRINT_DISTANCE


def test_short_narration_is_judged_by_the_absolute_ceiling_alone() -> None:
    prints = {**_tight_prints(), "normandy-run": _short_mover()}
    durations = {sid: 6.0 for sid in prints} | {"normandy-run": 1.7}
    assert perceptual.accent_drift(prints, durations) == {}
    # The same take at a length the spread rule may judge is still a drift.
    durations["normandy-run"] = perceptual.MIN_SPREAD_SECONDS
    assert "normandy-run" in perceptual.accent_drift(prints, durations)


def test_a_real_accent_switch_is_still_caught_on_a_short_narration() -> None:
    prints = {**_tight_prints(), "barn-mission": list(perceptual.voiceprint(_voice(f0=190, formant=2400), RATE))}
    drifted = perceptual.accent_drift(prints, {"barn-mission": 1.2})
    assert set(drifted) == {"barn-mission"}
    assert drifted["barn-mission"] > perceptual.MAX_PRINT_DISTANCE


def _spec(narrations: dict[str, str], **voiceover) -> SimpleNamespace:
    scenes = [SimpleNamespace(id=sid, narration=text, narration_speed=None) for sid, text in narrations.items()]
    over = {"enabled": True, "voice": "George", "language": None, "accent": None, "model": "eleven_v4", "speed": 1.0}
    over.update(voiceover)
    return SimpleNamespace(scenes=scenes, voiceover=SimpleNamespace(**over))


ENGLISH = {
    "intro": "This is the story of a team that ships what it promises to the people who trust it.",
    "s1": "And from there, the whole of the market came to see what we can do for them.",
    "s2": "We built it with the people who use it every day, and we listened to them.",
    "s3": "The platform is open, and the community makes it better with every release.",
    "s4": "Today it protects the teams that protect everyone else, all around the world.",
    "normandy-run": "Meet Marguerite.",
}


def _scenes(spec) -> tuple[SimpleNamespace, dict]:
    planned = [{"id": s.id, "start": 10.0 * i} for i, s in enumerate(spec.scenes)]
    return SimpleNamespace(planned=planned), {s["id"]: i for i, s in enumerate(planned)}


def _voices(short_seconds: float | None) -> dict:
    tight = _tight_prints()
    out = {sid: (tight[f"s{i}"], "en", 6.0) for i, sid in enumerate([k for k in ENGLISH if k != "normandy-run"])}
    out["normandy-run"] = (_short_mover(), "en", short_seconds)
    return out


def test_film_shape_short_take_raises_no_finding_with_its_duration() -> None:
    spec = _spec(ENGLISH)
    scenes, planned_at = _scenes(spec)
    assert quality._accent_drifts(spec, SimpleNamespace(voices=_voices(1.7)), scenes, planned_at) == []
    # A record kept before the duration was read (two-tuple) is judged as before.
    two = {sid: value[:2] for sid, value in _voices(None).items()}
    assert [sid for sid, _ in quality._accent_drifts(spec, SimpleNamespace(voices=two), scenes, planned_at)] == [
        "normandy-run"
    ]


def test_fix_never_advises_the_same_language_pin_again() -> None:
    pinned = _spec(ENGLISH)  # English text: the language is read as "en" and pinned already
    assert voice.narration_language(pinned) == "en"
    fix = quality.drift_fix(pinned, "en")
    assert "voiceover.language set" not in fix
    assert "already pinned" in fix and "regenerate the take" in fix and "`say` reading" in fix
    named = _spec(ENGLISH, language="en")
    assert "voiceover.language set" not in quality.drift_fix(named, "en")
    unknown = _spec({"a": "Bonjour à tous, voici la plateforme."})
    assert voice.narration_language(unknown) is None
    assert 'voiceover.language set ("fr")' in quality.drift_fix(unknown, "fr")


def test_drift_finding_carries_the_take_changing_fix() -> None:
    spec = _spec(ENGLISH)
    scenes, planned_at = _scenes(spec)
    found = quality._accent_drifts(spec, SimpleNamespace(voices=_voices(None)), scenes, planned_at)
    assert found and "regenerate the take" in found[0][1]
    assert "voiceover.language set" not in found[0][1]


@pytest.mark.parametrize(
    ("voices", "findings", "expected"),
    [
        ({}, 0, "Accent: not compared (no narration checked yet)."),
        ({"intro": (None, "en", 3.0)}, 0, "Accent: passed on the language heard, 1 narrations compared"),
        ({sid: (None, "en", 3.0) for sid in ENGLISH}, 0, "Accent: passed, 6 narrations compared."),
        ({sid: (None, "en", 3.0) for sid in ENGLISH}, 1, "Accent: 1 drift finding(s), 6 narrations compared."),
    ],
)
def test_accent_fact_line(voices: dict, findings: int, expected: str) -> None:
    line = quality.accent_fact(_spec(ENGLISH), SimpleNamespace(voices=voices), findings)
    assert line is not None
    assert line.startswith("Narration language pinned: en.")
    assert expected in line


def test_accent_fact_says_no_pin_and_nothing_without_narration() -> None:
    line = quality.accent_fact(_spec({"a": "Bonjour à tous."}), SimpleNamespace(voices={}), 0)
    assert line is not None and "pinned: none" in line
    assert quality.accent_fact(_spec({"a": ""}), SimpleNamespace(voices={}), 0) is None
    assert quality.accent_fact(_spec(ENGLISH, enabled=False), SimpleNamespace(voices={}), 0) is None


async def test_accent_line_reads_the_recorded_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.video_studio import voice_check

    async def recorded(target, spec, lexicon=None):
        return _voices(1.7)

    monkeypatch.setattr(voice_check, "narration_voices", recorded)
    line = await quality.accent_line(object(), _spec(ENGLISH))
    assert line is not None
    assert line.startswith("Narration language pinned: en. Accent: passed, 6 narrations compared. ")
    assert "Voiceprint distance to the median (ceiling 0.35): normandy-run 0.27" in line

    async def broken(target, spec, lexicon=None):
        raise RuntimeError("store down")

    monkeypatch.setattr(voice_check, "narration_voices", broken)
    assert "not compared" in (await quality.accent_line(object(), _spec(ENGLISH)) or "")


def test_quality_report_version_bumped() -> None:
    assert quality.QUALITY_REPORT_VERSION >= 62
