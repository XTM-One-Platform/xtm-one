"""A take placed without its heard words still keeps its last word's unvoiced final consonant (#3205 reopened).

On synthetic audio, after the retest of #3207 (brand film scene s09-openaev-b, "Each finding is proof, not a guess."):
the take had no heard word timing at placement, so the keep followed voiced frames only and dropped the final "s"
(kept to the last voiced frame and its 30 ms fade, 190 ms before the "s" stopped sounding).

* a take with no words, whose last word ends on a closure then an unvoiced "s", is kept through the "s", with no
  cut into the word and no blocking ``voice_segment`` finding;
* a leaked onset after a pause is still dropped without words, silent or faint pause alike;
* a silent closure past its bound still ends the word without words;
* a render records the words it heard in each take it plays (``drawing["takes"]``), and a splice that places that
  take again keeps them when its check record no longer places it, for the very sound they were heard in only.
"""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from app.services.video_studio import (narration_tail, render, stitch, voice,
                                       voice_check, voice_recheck)

RATE = stitch.MIX_RATE
TEXT = "Each finding is proof, not a guess."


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


def _faint(seconds: float, seed: int) -> np.ndarray:
    return (0.02 * _band_noise(seconds, 3000, 10000, seed)).astype(np.float32)


def _final_s(seconds: float = 0.19, seed: int = 31) -> np.ndarray:
    """The final "s" of "guess": at speech level, decaying over its last 40 ms."""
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


LEAD, SPEECH = 0.1, 2.3


def _take(closure: np.ndarray, after: np.ndarray | None = None) -> tuple[np.ndarray, float]:
    """The s09-openaev-b case: voice to 2.400 s, *closure*, the final "s" (190 ms), then *after* (300 ms of silence
    by default). Returns the take and where the "s" ends."""
    tail = _silence(0.3) if after is None else after
    take = np.concatenate([_silence(LEAD), _voiced(SPEECH, 4), closure, _final_s(), tail])
    return take, LEAD + SPEECH + len(closure) / RATE + 0.19


@pytest.mark.parametrize("closure_seconds", [0.0, 0.03, 0.05])
def test_a_take_without_words_keeps_its_final_unvoiced_consonant(closure_seconds: float) -> None:
    take, s_end = _take(_faint(closure_seconds, seed=41) if closure_seconds else _silence(0))
    _first, last = narration_tail.kept_span(take, RATE, None, TEXT)
    # Kept through the "s" to its decay, the fade over that decay: never at the last voiced frame and its fade.
    fade_start = last - round(narration_tail.FADE_OUT_SECONDS * RATE)
    assert fade_start >= round((s_end - 0.04 - narration_tail.FRAME_SECONDS) * RATE)
    assert last / RATE <= s_end + narration_tail.FADE_OUT_SECONDS + 2 * narration_tail.FRAME_SECONDS
    word_end = narration_tail.last_word_end(take, RATE, None, TEXT)
    assert narration_tail.audible_word_end(take, RATE, word_end) <= last / RATE


def test_a_take_without_words_places_with_no_cut_and_no_blocking_finding(tmp_path: Path) -> None:
    take, _s_end = _take(_faint(0.03, seed=41))
    path = _write(tmp_path / "s09.wav", take)
    stem = stitch.stitch(
        [stitch.Segment("s09-openaev-b", path, 0.5, TEXT, None)],
        duration=0.5 + len(take) / RATE + 0.5,
        out_path=str(tmp_path / "stem.wav"),
    )
    trim = stem.placements[0].trim
    assert trim is not None and trim.heard_end is None
    assert trim.cut_into_word_ms < narration_tail.CUT_BLOCK_MS and not trim.cuts_word
    assert stem.placements[0].tail == ()
    assert [f for f in render.tail_findings(stem) if f.data.get("cause") == "cut_word"] == []


@pytest.mark.parametrize("pause", ["silent", "faint"])
def test_a_leaked_onset_after_a_pause_is_still_dropped_without_words(pause: str) -> None:
    gap = _silence(0.1) if pause == "silent" else _faint(0.1, seed=42)
    leaked = (0.35 * _band_noise(0.15, 3000, 10000, 24)).astype(np.float32)
    take, s_end = _take(_faint(0.03, seed=41), np.concatenate([gap, leaked, _silence(0.2)]))
    _first, last = narration_tail.kept_span(take, RATE, None, TEXT)
    assert last / RATE <= s_end + narration_tail.FADE_OUT_SECONDS + 2 * narration_tail.FRAME_SECONDS


def test_a_silent_closure_past_its_bound_still_ends_the_word_without_words() -> None:
    silent = narration_tail.SILENT_CLOSURE_SECONDS + 2 * narration_tail.FRAME_SECONDS
    take, _s_end = _take(_silence(silent))
    _first, last = narration_tail.kept_span(take, RATE, None, TEXT)
    assert last / RATE <= LEAD + SPEECH + narration_tail.FADE_OUT_SECONDS + narration_tail.FRAME_SECONDS + 1e-3


WORDS = (("Each", 0.1, 0.3), ("finding", 0.35, 0.8), ("is", 0.85, 1.0), ("guess.", 2.0, 2.3))


def test_a_render_records_the_words_heard_in_each_take_it_plays(tmp_path: Path) -> None:
    path = _write(tmp_path / "take.wav", _take(_silence(0))[0])
    attempt = voice_check.Attempt("marin", "same", path, 2.9)
    attempt.object_name = "cache/s09.wav"
    attempt.words, attempt.heard_digest = WORDS, voice_check.take_digest(path)
    segment = voice_check.SpokenSegment("s09", path, 2.9, voice_check.PASSED, [attempt])
    marks = SimpleNamespace(said={})
    found = asyncio.run(voice_recheck.played([segment], {"s09": path}, {"s09": "d"}, marks, {}))
    kept = found["takes"]["s09"]
    assert kept["words"] == [list(word) for word in WORDS]
    assert kept["words_digest"] == voice_check.take_digest(path)


def _splice(monkeypatch, tmp_path: Path, take: dict, samples: np.ndarray) -> voice_check.SpokenSegment | None:
    source = _write(tmp_path / "cached.wav", samples)

    async def fetch(_name, out_path):
        Path(out_path).write_bytes(Path(source).read_bytes())
        return True

    async def load(_digest):
        # A newer check placed another take: the record no longer places the one the render played.
        return {"status": voice_check.PASSED, "placed": "cache/newer.wav", "version": voice_check.RECORD_VERSION}

    monkeypatch.setattr(voice, "fetch", fetch)
    monkeypatch.setattr(voice_check, "load_record", load)
    line = voice.Line("s09", TEXT, None, None)
    return asyncio.run(voice_check.place_kept(line, take, workdir=str(tmp_path), video_speed=1.0))


def test_a_splice_keeps_the_words_its_render_heard_when_the_record_places_another_take(monkeypatch, tmp_path):
    samples = _take(_silence(0))[0]
    digest = voice_check.take_digest(_write(tmp_path / "ref.wav", samples))
    take = {"take": "cache/s09.wav", "digest": "d", "words": [list(w) for w in WORDS], "words_digest": digest}
    spoken = _splice(monkeypatch, tmp_path, take, samples)
    assert spoken is not None and spoken.heard_words == WORDS and spoken.heard_digest == digest


def test_a_splice_drops_words_heard_in_another_sound(monkeypatch, tmp_path):
    samples = _take(_silence(0))[0]
    take = {"take": "cache/s09.wav", "digest": "d", "words": [list(w) for w in WORDS], "words_digest": "0" * 64}
    spoken = _splice(monkeypatch, tmp_path, take, samples)
    assert spoken is not None and spoken.heard_words is None
