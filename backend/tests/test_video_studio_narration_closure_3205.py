"""A short closure inside a narration's last word never ends its kept span (#3205), on synthetic audio only.

* a take whose last word has a 30 ms closure (faint, under the speech level the keep follows, over the bed the
  measure reads) before its final "s" is kept through the "s": no cut into the word, no ``voice_segment`` finding;
* a leaked onset of the next sentence after a pause is still dropped, silent or faint pause alike;
* a closure of real silence longer than :data:`narration_tail.SILENT_CLOSURE_SECONDS` still ends the word.
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest

from app.services.video_studio import narration_tail, render, stitch

RATE = stitch.MIX_RATE
TEXT = "Turn findings into investigations."


def _band_noise(seconds: float, lo: float, hi: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = round(seconds * RATE)
    spectrum = np.fft.rfft(rng.standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1.0 / RATE)
    spectrum[(freqs < lo) | (freqs > hi)] = 0
    band = np.fft.irfft(spectrum, n)
    return np.asarray(band / np.max(np.abs(band)), dtype=np.float32)


def _voiced(seconds: float, seed: int) -> np.ndarray:
    t = np.arange(round(seconds * RATE)) / RATE
    harmonics = sum(np.sin(2 * np.pi * 140 * k * t + k) / k for k in range(1, 16))
    envelope = 0.6 + 0.4 * np.sin(2 * np.pi * 4.0 * t + seed) ** 2
    signal = harmonics * envelope + 0.05 * _band_noise(seconds, 150, 2500, seed)
    return np.asarray(0.4 * signal / np.max(np.abs(signal)), dtype=np.float32)


def _silence(seconds: float) -> np.ndarray:
    return np.zeros(round(seconds * RATE), np.float32)


def _faint(seconds: float, seed: int, level: float = 0.02) -> np.ndarray:
    """A closure as a slowed take sounds it: high-band energy over the bed, far under the speech level."""
    return (level * _band_noise(seconds, 3000, 10000, seed)).astype(np.float32)


def _final_s(seconds: float = 0.2, seed: int = 31) -> np.ndarray:
    """A final "s" at speech level, decaying over its last 40 ms."""
    noise = 0.3 * _band_noise(seconds, 4000, 10000, seed)
    fade = np.ones(len(noise), np.float32)
    tail = round(0.04 * RATE)
    fade[-tail:] = np.linspace(1.0, 0.0, tail, dtype=np.float32)
    return np.asarray(noise * fade, dtype=np.float32)


def _write(path: Path, samples: np.ndarray) -> str:
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
    path.write_bytes(header + b"data" + struct.pack("<I", len(pcm)) + pcm)
    return str(path)


LEAD, SPEECH = 0.2, 1.2


def _take(closure: np.ndarray, after: np.ndarray | None = None) -> tuple[np.ndarray, tuple, float]:
    """A take ending on "investigations": voice, *closure*, its final "s", then *after* (default 300 ms of silence);
    the words heard with the last one's end 290 ms before the voice stops. Returns the take, its words and where the
    "s" ends."""
    voice_end = LEAD + SPEECH
    tail = _silence(0.3) if after is None else after
    take = np.concatenate([_silence(LEAD), _voiced(SPEECH, 4), closure, _final_s(), tail])
    words = (
        ("Turn", LEAD, LEAD + 0.2),
        ("findings", LEAD + 0.25, LEAD + 0.5),
        ("into", LEAD + 0.55, LEAD + 0.7),
        ("investigations.", LEAD + 0.75, voice_end - 0.29),
    )
    return take, words, voice_end + len(closure) / RATE + 0.2


@pytest.mark.parametrize("closure_seconds", [0.03, 0.04, 0.05])
def test_a_closure_before_the_final_s_is_kept_whole(closure_seconds: float) -> None:
    take, words, s_end = _take(_faint(closure_seconds, seed=41))
    _first, last = narration_tail.kept_span(take, RATE, words, TEXT)
    # Kept through the "s" to its decay, the fade out over that decay: the keep goes as far as the measure.
    fade_start = last - round(narration_tail.FADE_OUT_SECONDS * RATE)
    assert fade_start >= round((s_end - 0.04 - narration_tail.FRAME_SECONDS) * RATE)
    assert last / RATE <= s_end + narration_tail.FADE_OUT_SECONDS + 2 * narration_tail.FRAME_SECONDS
    word_end = narration_tail.last_word_end(take, RATE, words, TEXT)
    assert narration_tail.audible_word_end(take, RATE, word_end) <= last / RATE


def test_the_closure_take_places_with_no_cut_and_no_blocking_finding(tmp_path: Path) -> None:
    take, words, _s_end = _take(_faint(0.03, seed=41))
    path = _write(tmp_path / "c.wav", take)
    stem = stitch.stitch(
        [stitch.Segment("c", path, 0.5, TEXT, words)],
        duration=0.5 + len(take) / RATE + 0.5,
        out_path=str(tmp_path / "stem.wav"),
    )
    trim = stem.placements[0].trim
    assert trim is not None and trim.cut_into_word_ms == 0 and not trim.cuts_word
    assert stem.placements[0].tail == ()
    assert [f for f in render.tail_findings(stem) if f.data.get("cause") == "cut_word"] == []


@pytest.mark.parametrize("pause", ["silent", "faint"])
def test_a_leaked_onset_after_a_pause_is_still_dropped(pause: str) -> None:
    gap = _silence(0.1) if pause == "silent" else _faint(0.1, seed=42)
    leaked = (0.35 * _band_noise(0.15, 3000, 10000, 24)).astype(np.float32)
    take, words, s_end = _take(_faint(0.03, seed=41), np.concatenate([gap, leaked, _silence(0.2)]))
    _first, last = narration_tail.kept_span(take, RATE, words, TEXT)
    # Kept to the word's "s" and its fade, never into the onset after the pause.
    assert last / RATE <= s_end + narration_tail.FADE_OUT_SECONDS + 2 * narration_tail.FRAME_SECONDS


def test_a_silent_closure_past_its_bound_still_ends_the_word() -> None:
    silent = narration_tail.SILENT_CLOSURE_SECONDS + 2 * narration_tail.FRAME_SECONDS
    take, words, _s_end = _take(_silence(silent))
    _first, last = narration_tail.kept_span(take, RATE, words, TEXT)
    assert last / RATE <= LEAD + SPEECH + narration_tail.FADE_OUT_SECONDS + narration_tail.FRAME_SECONDS + 1e-3
