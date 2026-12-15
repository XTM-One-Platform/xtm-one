"""A narration's last word keeps its final consonant however early its speech-to-text end is (#3149), on synthetic
audio only.

* the tail follows the last word's sound until it falls away, a hard ceiling only, never a fixed 250 ms reach from
  the speech-to-text end: "investigations" heard 190 to 350 ms early keeps its final "s";
* a kept span that still cuts into a sounding last word is a blocking ``voice_segment`` finding (cause ``cut_word``),
  never a facts line, its cut measured or stated "at least" when the measure reaches its cap;
* the report never prints "-0 dB" and a gate window always reads from its start to its end.
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest
from app.services.video_studio import (narration_tail, render, render_checks,
                                       stitch)

RATE = stitch.MIX_RATE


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


def _final_s(seconds: float, seed: int = 31) -> np.ndarray:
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


TEXT = "Run investigations."


def _investigations(early: float, s_seconds: float = 0.2) -> tuple[np.ndarray, tuple, float]:
    """A take ending on "investigations": 1.2 s of voice, its final "s", 300 ms of silence; the words heard with the
    last one's end *early* seconds before the voice stops. Returns the take, its words and where the "s" ends."""
    lead, speech = 0.2, 1.2
    take = np.concatenate([_silence(lead), _voiced(speech, 4), _final_s(s_seconds), _silence(0.3)])
    voice_end = lead + speech
    words = (("Run", lead, lead + 0.3), ("investigations.", lead + 0.35, voice_end - early))
    return take, words, voice_end + s_seconds


@pytest.mark.parametrize("early", [0.19, 0.24, 0.29, 0.35])
def test_investigations_heard_early_keeps_its_final_s(early: float) -> None:
    take, words, s_end = _investigations(early)
    _first, last = narration_tail.kept_span(take, RATE, words, TEXT)
    # The "s" is kept at speech level to its decay (its last 40 ms), the fade out over that decay, never earlier.
    fade_start = last - round(narration_tail.FADE_OUT_SECONDS * RATE)
    assert fade_start >= round((s_end - 0.04 - narration_tail.FRAME_SECONDS) * RATE)
    # Past the 250 ms the reach used to stop at: the cut #3149 reported is gone.
    assert last / RATE > words[-1][2] + narration_tail.WORD_REACH_SECONDS + narration_tail.FADE_OUT_SECONDS
    # And never far past it: the tail stops where the sound falls away, not at the ceiling.
    assert last / RATE <= s_end + narration_tail.FADE_OUT_SECONDS + 2 * narration_tail.FRAME_SECONDS


@pytest.mark.parametrize("early", [0.19, 0.29])
def test_the_kept_final_s_sounds_in_the_placed_stem_and_nothing_blocks(tmp_path: Path, early: float) -> None:
    take, words, s_end = _investigations(early)
    path = _write(tmp_path / "i.wav", take)
    stem = stitch.stitch(
        [stitch.Segment("i", path, 0.5, TEXT, words)],
        duration=0.5 + len(take) / RATE + 0.5,
        out_path=str(tmp_path / "stem.wav"),
    )
    placement = stem.placements[0]
    trim = placement.trim
    assert trim is not None and not trim.cuts_word and trim.cut_into_word_ms < narration_tail.CUT_BLOCK_MS
    # The 4-10 kHz energy of the "s" is still there just before the fade out starts.
    placed = narration_tail.shape(take, RATE, (round(trim.kept_from * RATE), round(trim.kept_to * RATE)))
    lo, hi = round((s_end - 0.08) * RATE), round((s_end - 0.05) * RATE)
    assert float(np.sqrt(np.mean(placed[lo:hi] ** 2))) > 0.05
    assert placement.tail == ()
    assert [f for f in render.tail_findings(stem) if f.data.get("cause") == "cut_word"] == []


def test_a_word_still_sounding_at_the_ceiling_is_a_blocking_finding_with_a_measured_cut(tmp_path: Path) -> None:
    # A final "s" 600 ms long, heard 290 ms early: past the ceiling, the trim cannot keep it whole.
    take, words, s_end = _investigations(0.29, s_seconds=0.6)
    path = _write(tmp_path / "c.wav", take)
    stem = stitch.stitch(
        [stitch.Segment("c", path, 1.0, TEXT, words)],
        duration=1.0 + len(take) / RATE + 0.5,
        out_path=str(tmp_path / "stem.wav"),
    )
    trim = stem.placements[0].trim
    assert trim is not None and trim.cuts_word
    assert trim.audible_end is not None and trim.audible_end >= s_end - 0.05
    assert not trim.cut_is_lower_bound
    [finding] = [f for f in render.tail_findings(stem, offset=0.5) if f.data.get("cause") == "cut_word"]
    assert finding.kind == render_checks.VOICE_SEGMENT and finding.severity == render_checks.FAIL
    assert finding.data["ms"] == trim.cut_into_word_ms and finding.data["lower_bound"] is False
    assert f"cut {trim.cut_into_word_ms} ms inside its last word" in finding.message
    assert finding.at == pytest.approx(0.5 + trim.kept_to, abs=1e-6)
    # A preview of another scene does not grade it.
    assert render.tail_findings(stem, scene_id="other") == []


def test_a_cut_measured_to_the_cap_is_stated_as_a_lower_bound() -> None:
    word_end = 1.40
    trim = narration_tail.Trim(
        kept_from=0.2,
        kept_to=1.90,
        length=3.0,
        word_end=word_end,
        heard_end=word_end,
        gate_from=1.90,
        gate_to=2.9,
        audible_end=word_end + narration_tail.AUDIBLE_REACH_SECONDS,
    )
    assert trim.cuts_word and trim.cut_is_lower_bound
    report = trim.as_dict()
    assert report["cut_is_lower_bound"] is True
    [line] = render_checks.narration_trim_lines([{"scene_id": "x", **report}])
    assert f"Warning: the trim cuts at least {trim.cut_into_word_ms} ms inside the last word" in line
    assert "(it ends at or after 2.400 s)" in line


def test_a_cut_under_the_block_threshold_is_no_finding() -> None:
    trim = narration_tail.Trim(0.2, 1.43, 1.8, 1.45, 1.45, 1.57, 1.8)
    assert trim.cut_into_word_ms == 20 and not trim.cuts_word


def test_a_word_timed_past_the_take_s_end_is_no_cut() -> None:
    # The take kept to its end; a speech-to-text time after it is not audio the trim dropped.
    trim = narration_tail.Trim(0.0, 0.5, 0.5, 2.3, 2.3, 0.5, 0.5, audible_end=0.5)
    assert trim.cut_into_word_ms == 0 and not trim.cuts_word


def test_a_level_that_rounds_to_zero_never_reads_minus_zero() -> None:
    trim = narration_tail.Trim(0.2, 1.6, 1.8, 1.45, 1.45, 1.57, 1.8, (), -0.5)
    [line] = render_checks.narration_trim_lines([{"scene_id": "z", **trim.as_dict()}])
    assert "-0 dB" not in line and "loudest 0 dB over the bed" in line


def test_a_gate_window_past_the_take_reads_from_its_start_to_its_start() -> None:
    take = np.concatenate([_silence(0.2), _voiced(1.0, 5)])
    trim = narration_tail.trim_of(
        take,
        RATE,
        (0, len(take)),
        words=(("Stop", 0.2, 1.2),),
        word_end=1.2,
        after=len(take) / RATE + 0.001,
        until=len(take) / RATE,
        bursts=(),
        placed=take,
    )
    gate = trim.as_dict()["gate"]
    assert gate["from"] <= gate["to"] and gate["listened_ms"] == 0
