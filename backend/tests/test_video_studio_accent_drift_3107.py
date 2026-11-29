"""Narration accent drift, issue #3107: takes of one voice reading other words are not a drift, another voice is,
and every report gives each narration's distance to the median voiceprint."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from app.services.video_studio import perceptual, quality

RATE = 24000
#: Formants (Hz) of the vowels a sentence draws its syllables from.
VOWELS = (
    (730, 1090, 2440),
    (530, 1840, 2480),
    (270, 2290, 3010),
    (570, 840, 2410),
    (300, 870, 2240),
    (660, 1720, 2410),
    (490, 1350, 1690),
)


def _syllable(rng: np.random.Generator, f0: float, scale: float, seconds: float) -> np.ndarray:
    t = np.arange(int(RATE * seconds)) / RATE
    out = np.zeros_like(t)
    formants = VOWELS[rng.integers(len(VOWELS))]
    for k in range(1, 60):
        f = f0 * k
        if f > 7000:
            break
        gain = 1.0 / k + sum(
            g * np.exp(-(((f - fm * scale) / (110 * scale)) ** 2))
            for fm, g in zip(formants, (1.5, 0.8, 0.4), strict=True)
        )
        out += gain * np.sin(2 * np.pi * f * t + rng.uniform(0, 2 * np.pi))
    return out * np.hanning(t.size)


def _fricative(rng: np.random.Generator, scale: float, seconds: float) -> np.ndarray:
    n = int(RATE * seconds)
    spectrum = np.fft.rfft(rng.standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1 / RATE)
    centre = rng.choice([3500, 5000, 6000]) * scale
    spectrum *= np.exp(-(((freqs - centre) / 1500) ** 2))
    return np.fft.irfft(spectrum, n) * np.hanning(n) * rng.uniform(0.2, 0.8)


def _sentence(seed: int, seconds: float, *, f0: float = 115.0, scale: float = 1.0) -> np.ndarray:
    """One voice (*f0*, vocal tract *scale*) saying a sentence: its own mix of vowels and fricatives, set by *seed*."""
    rng = np.random.default_rng(seed)
    parts: list[np.ndarray] = []
    total = int(RATE * seconds)
    fricatives = rng.uniform(0.05, 0.4)
    while sum(part.size for part in parts) < total:
        length = rng.uniform(0.08, 0.22)
        if rng.random() < fricatives:
            parts.append(_fricative(rng, scale, length))
        else:
            parts.append(_syllable(rng, f0 * rng.uniform(0.9, 1.1), scale, length))
    out = np.concatenate(parts)[:total]
    return out / np.abs(out).max() * 0.8


def _same_voice() -> tuple[dict[str, list], dict[str, float]]:
    lengths = {f"s{i}": 2.0 + 0.5 * i for i in range(13)}
    prints = {
        sid: list(perceptual.voiceprint(_sentence(i, seconds), RATE))
        for i, (sid, seconds) in enumerate(lengths.items())
    }
    return prints, lengths


def test_takes_of_one_voice_reading_other_words_do_not_drift() -> None:
    prints, lengths = _same_voice()
    assert perceptual.accent_drift(prints, lengths) == {}
    assert perceptual.accent_drift(prints) == {}


def test_another_voice_still_drifts() -> None:
    prints, lengths = _same_voice()
    prints["other"] = list(perceptual.voiceprint(_sentence(99, 3.0, f0=210.0, scale=1.17), RATE))
    lengths["other"] = 3.0
    drifted = perceptual.accent_drift(prints, lengths)
    assert set(drifted) == {"other"}
    assert drifted["other"] > perceptual.MAX_PRINT_DISTANCE


def test_ceiling_sits_over_the_measured_same_voice_spread() -> None:
    # Issue #3107: fresh takes of one voice reached 0.237 from their median, the halves of one take 0.284 apart.
    assert perceptual.MAX_PRINT_DISTANCE > 0.284
    assert perceptual.MIN_PRINT_DISTANCE >= 0.12


def test_print_distances_are_readable_per_narration() -> None:
    prints, _ = _same_voice()
    distances = perceptual.print_distances(prints)
    assert set(distances) == set(prints)
    assert all(0.0 <= value < perceptual.MAX_PRINT_DISTANCE for value in distances.values())
    assert perceptual.print_distances(dict(list(prints.items())[:2])) == {}


def test_report_line_names_each_distance_and_the_ceiling() -> None:
    prints, lengths = _same_voice()
    spec = SimpleNamespace(
        scenes=[SimpleNamespace(id=sid, narration="A sentence.") for sid in prints],
        voiceover=SimpleNamespace(enabled=True, language="en"),
    )
    facts = SimpleNamespace(voices={sid: (prints[sid], "en", lengths[sid]) for sid in prints})
    line = quality.print_distance_line(spec, facts)
    assert line is not None
    assert line.startswith(f"Voiceprint distance to the median (ceiling {perceptual.MAX_PRINT_DISTANCE:.2f}): ")
    assert all(sid in line for sid in prints)
    assert quality.print_distance_line(spec, SimpleNamespace(voices={})) is None


def test_quality_report_version_bumped() -> None:
    assert quality.QUALITY_REPORT_VERSION >= 63
