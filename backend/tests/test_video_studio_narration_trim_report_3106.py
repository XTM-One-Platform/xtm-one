"""The quality report states each narration's trim and tail gate (#3106), on synthetic audio only.

* placed with its text, a take's placement carries what was kept (head and tail times, ms dropped at each end) and
  the gate's result (burst found or not, its level over the bed);
* the render's checks carry it per narration (``narrations``, additive: absent when none), a preview its own scene's;
* the report line says the kept span, the ms dropped and the gate, and warns when the trim cuts inside the last heard
  word;
* a take placed whole (no text) reports nothing.
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np

from app.services.video_studio import narration_tail, render, render_checks, stitch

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


def _write(path: Path, samples: np.ndarray) -> str:
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
    path.write_bytes(header + b"data" + struct.pack("<I", len(pcm)) + pcm)
    return str(path)


def _take(tail: np.ndarray, *, lead: float = 0.3, speech: float = 1.2) -> tuple[np.ndarray, float, float]:
    body = np.concatenate([np.zeros(round(lead * RATE), np.float32), _voiced(speech, 1), tail])
    return body, lead, lead + speech


def _words(start: float, end: float) -> tuple[tuple[str, float, float], ...]:
    middle = (start + end) / 2
    return (("Stop", start, middle - 0.05), ("cuts.", middle, end))


def test_a_placed_take_reports_its_kept_span_the_ms_dropped_and_the_gate(tmp_path: Path) -> None:
    # A take ending on 300 ms of silence after its last word: trimmed at both ends, nothing heard after it.
    take, start, end = _take(np.zeros(round(0.3 * RATE), np.float32))
    path = _write(tmp_path / "a.wav", take)
    stem = stitch.stitch(
        [stitch.Segment("a", path, 1.0, "Stop cuts.", _words(start, end))],
        duration=4.0,
        out_path=str(tmp_path / "stem.wav"),
    )
    trim = stem.placements[0].trim
    assert trim is not None
    assert trim.kept_from <= start and trim.kept_to >= end
    assert trim.head_dropped_ms > 0 and trim.tail_dropped_ms > 0
    assert trim.head_dropped_ms == round(trim.kept_from * 1000)
    assert trim.tail_dropped_ms == round((len(take) / RATE - trim.kept_to) * 1000)
    assert trim.bursts == () and trim.cut_into_word_ms == 0
    report = trim.as_dict()
    assert report["gate"]["burst"] is False and report["dropped_ms"]["head"] == trim.head_dropped_ms
    # The render's checks carry it, where the narration starts in the MP4.
    [entry] = render.narration_trims(stem, offset=0.5)
    assert entry["scene_id"] == "a" and entry["at"] == 0.5 and entry["kept"] == report["kept"]


def test_a_burst_left_after_the_last_word_is_reported_with_its_level() -> None:
    hiss = (0.08 * _band_noise(0.3, 3000, 10000, 11)).astype(np.float32)
    take, start, end = _take(hiss)
    words = _words(start, end)
    after = narration_tail.last_word_end(take, RATE, words, "Stop cuts.") + narration_tail.RELEASE_SECONDS
    until = len(take) / RATE
    # The take placed untrimmed (what the gate refuses): the burst and its level are reported.
    bursts = narration_tail.tail_bursts(take, RATE, after=after, until=until, speech=take)
    trim = narration_tail.trim_of(
        take,
        RATE,
        (0, len(take)),
        words=words,
        word_end=after - narration_tail.RELEASE_SECONDS,
        after=after,
        until=until,
        bursts=bursts,
        placed=take,
    )
    gate = trim.as_dict()["gate"]
    assert gate["burst"] is True and gate["bursts"] == len(bursts) >= 1
    assert gate["over_db"] >= narration_tail.BURST_DB and gate["burst_ms"] >= 60
    [line] = render_checks.narration_trim_lines([{"scene_id": "s1", **trim.as_dict()}])
    assert "tail gate: burst found" in line and "dB over the bed" in line


def test_the_report_line_warns_when_the_trim_cuts_inside_the_last_heard_word() -> None:
    trim = narration_tail.Trim(
        kept_from=0.25,
        kept_to=1.40,
        length=1.80,
        word_end=1.45,
        heard_end=1.45,
        gate_from=1.57,
        gate_to=1.80,
        peak_db=4.2,
    )
    assert trim.cut_into_word_ms == 50
    [line] = render_checks.narration_trim_lines([{"scene_id": "s3", "at": 2.0, **trim.as_dict()}])
    assert "kept 0.250 to 1.400 s of its 1.800 s take" in line
    assert "250 ms dropped at the head and 400 ms at the tail" in line
    assert "tail gate: no burst (loudest 4 dB over the bed)" in line
    assert "Warning: the trim cuts 50 ms inside the last heard word" in line
    # Kept whole: no warning.
    whole = narration_tail.Trim(0.2, 1.6, 1.8, 1.45, 1.45, 1.57, 1.8)
    [plain] = render_checks.narration_trim_lines([{"scene_id": "s3", **whole.as_dict()}])
    assert "Warning" not in plain and plain.endswith("tail gate: no burst.")


def test_the_checks_store_it_additively_and_read_it_back() -> None:
    trim = narration_tail.Trim(0.2, 1.6, 1.8, 1.45, 1.45, 1.57, 1.8, (), 3.0)
    entry = {"scene_id": "s1", "at": 0.0, **trim.as_dict()}
    checks = render_checks.Checks(narrations=[entry])
    stored = checks.as_dict()
    assert stored["narrations"] == [entry]
    assert render_checks.Checks.from_dict(stored).narrations == [entry]
    # Nothing placed with its text: the key is not written (the stored schema is unchanged).
    assert "narrations" not in render_checks.Checks().as_dict()
    assert render_checks.Checks.from_dict({}).narrations == []
    assert any(line.startswith("Narration `s1`: kept") for line in render_checks.check_lines(stored))


def test_a_take_placed_whole_and_a_neighbour_of_a_preview_report_nothing(tmp_path: Path) -> None:
    take, start, end = _take(np.zeros(round(0.2 * RATE), np.float32))
    a = _write(tmp_path / "a.wav", take)
    b = _write(tmp_path / "b.wav", take)
    stem = stitch.stitch(
        [stitch.Segment("a", a, 0.0), stitch.Segment("b", b, 2.5, "Stop cuts.", _words(start, end))],
        duration=5.0,
        out_path=str(tmp_path / "stem.wav"),
    )
    assert stem.placements[0].trim is None
    assert [e["scene_id"] for e in render.narration_trims(stem)] == ["b"]
    assert render.narration_trims(stem, scene_id="a") == []
    assert render.narration_trims(None) == []
