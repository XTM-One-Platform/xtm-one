"""Narration takes kept to their own words when placed (#3088), on synthetic audio only.

* a take whose speech model started the next scene's "S" after its last word: placed, scene A holds no energy over
  the bed after its last word (+120 ms) and steps no more than 12 dB in 5 ms at its end;
* a take with 250 ms of hiss after its last word is trimmed and faded; the gate flags the untrimmed case;
* the head: a tail of the previous sentence before the first word is dropped;
* a take with no text is placed as before (whole, edge fades), and the take's file is never changed;
* the words keep their place and pace is read on the trimmed take;
* the render's finding: a burst still heard after the last word refuses the render (``voice_segment``, cause tail);
* the last word's own unvoiced release (a final s, t or k) past an early speech-to-text end is kept whole and the
  fade starts after it; a leaked onset after a gap is still dropped; a first word that starts unvoiced keeps it.
"""

from __future__ import annotations

import hashlib
import struct
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from app.services.video_studio import (narration_tail, render, render_checks,
                                       stitch)
from app.services.video_studio.speech_timing import read_wav

RATE = stitch.MIX_RATE


def _band_noise(seconds: float, lo: float, hi: float, seed: int, rate: int = RATE) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = round(seconds * rate)
    spectrum = np.fft.rfft(rng.standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1.0 / rate)
    spectrum[(freqs < lo) | (freqs > hi)] = 0
    band = np.fft.irfft(spectrum, n)
    return np.asarray(band / np.max(np.abs(band)), dtype=np.float32)


def _voiced(seconds: float, seed: int, rate: int = RATE) -> np.ndarray:
    """Speech-like voiced sound: a 140 Hz pulse train through a low band, under a syllable envelope."""
    t = np.arange(round(seconds * rate)) / rate
    harmonics = sum(np.sin(2 * np.pi * 140 * k * t + k) / k for k in range(1, 16))
    envelope = 0.6 + 0.4 * np.sin(2 * np.pi * 4.0 * t + seed) ** 2
    signal = harmonics * envelope + 0.05 * _band_noise(seconds, 150, 2500, seed, rate)
    return np.asarray(0.4 * signal / np.max(np.abs(signal)), dtype=np.float32)


def _sibilant(seconds: float, seed: int, level: float = 0.3, rate: int = RATE) -> np.ndarray:
    return (level * _band_noise(seconds, 3000, 10000, seed, rate)).astype(np.float32)


def _write(path: Path, samples: np.ndarray, rate: int = RATE) -> str:
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    path.write_bytes(header + b"data" + struct.pack("<I", len(pcm)) + pcm)
    return str(path)


def _take(
    tail: np.ndarray, *, lead: float = 0.1, speech: float = 1.2, seed: int = 1
) -> tuple[np.ndarray, float, float]:
    """A take: *lead* s of silence, *speech* s of voice, then *tail*; with its voice's start and end."""
    body = np.concatenate([np.zeros(round(lead * RATE), np.float32), _voiced(speech, seed), tail])
    return body, lead, lead + speech


def _words(start: float, end: float) -> tuple[tuple[str, float, float], ...]:
    middle = (start + end) / 2
    return (("Stop", start, middle - 0.05), ("here.", middle, end))


def _db(x: np.ndarray) -> float:
    return float(10.0 * np.log10(float(np.mean(np.asarray(x, np.float64) ** 2)) + 1e-12))


#: Where the music bed sits under the voice in the mix (between ``music_level``'s 6 and 28 dB): what a step ends on.
BED_UNDER_VOICE_DB = 24.0


def _max_step_db(samples: np.ndarray, at: int, voice: np.ndarray, rate: int = RATE) -> float:
    """The largest level drop between 5 ms windows around sample *at*, over a bed :data:`BED_UNDER_VOICE_DB` under the
    *voice*'s level (its loudest 5 ms windows): what the ear hears as a cut."""
    w = round(0.005 * rate)
    speech = float(np.percentile([_db(voice[i : i + w]) for i in range(0, len(voice) - w, w)], 95))
    bed = speech - BED_UNDER_VOICE_DB
    levels = [
        max(bed, _db(samples[i : i + w])) for i in range(max(0, at - 6 * w), min(len(samples) - w, at + 6 * w), w)
    ]
    return max((a - b for a, b in pairwise(levels)), default=0.0)


def test_a_leaked_s_of_the_next_scene_is_never_placed_after_the_last_word(tmp_path: Path) -> None:
    # Scene A's take ends, after a pause, with 150 ms of the "S" of scene B's "Seven", cut hard: what the speech model
    # did (the next sentence's onset comes after the pause between sentences).
    take_a, start_a, end_a = _take(
        np.concatenate([np.zeros(round(0.06 * RATE), np.float32), _sibilant(0.15, seed=7, level=0.35)])
    )
    take_b, start_b, end_b = _take(np.zeros(round(0.05 * RATE), np.float32), seed=2)
    a = _write(tmp_path / "a.wav", take_a)
    b = _write(tmp_path / "b.wav", np.concatenate([_sibilant(0.12, seed=8), take_b]))
    digest = hashlib.sha256((tmp_path / "a.wav").read_bytes()).hexdigest()
    boundary = 0.5 + len(take_a) / RATE
    stem = stitch.stitch(
        [
            stitch.Segment("a", a, 0.5, "Stop here.", _words(start_a, end_a)),
            stitch.Segment(
                "b", b, boundary, "Seven sins.", (("Seven", 0.12 + start_b, 0.6), ("sins.", 0.65, 0.12 + end_b))
            ),
        ],
        duration=boundary + len(take_b) / RATE + 0.5,
        out_path=str(tmp_path / "stem.wav"),
    )
    samples, _rate = read_wav(stem.path)
    last_word = round((0.5 + end_a + narration_tail.RELEASE_SECONDS) * RATE)
    after = samples[last_word : round(boundary * RATE)]
    # No energy over the bed (silence here) after the last word plus its release.
    assert _db(after) < -60.0
    # No hard cut: the end of the take steps no more than 12 dB in 5 ms.
    kept = stem.placements[0].kept
    assert kept is not None
    a_end = stem.placements[0].first + kept[1]
    assert _max_step_db(samples, a_end, take_a) <= 12.0
    # The measure sees the fault: the take cut hard on its S (a scene cut through it) steps far more.
    assert _max_step_db(np.concatenate([take_a, np.zeros(RATE // 10, np.float32)]), len(take_a), take_a) > 12.0
    # Nothing heard after it: no burst on its placement. The take's file is unchanged (the voice cache stays valid).
    assert stem.placements[0].tail == ()
    assert hashlib.sha256((tmp_path / "a.wav").read_bytes()).hexdigest() == digest
    # Scene B: the leaked tail of the previous sentence before its first word is dropped too.
    first_b = stem.placements[1].first
    assert _db(samples[first_b : first_b + round(0.08 * RATE)]) < -60.0


def test_a_hiss_after_the_last_word_is_trimmed_faded_and_the_gate_flags_it_untrimmed() -> None:
    hiss = _sibilant(0.25, seed=11, level=0.08)
    take, start, end = _take(hiss)
    words = _words(start, end)
    first, last = narration_tail.kept_span(take, RATE, words, "Stop here.")
    # Kept to the last word and its release, never into the hiss.
    assert end <= last / RATE <= end + narration_tail.WORD_REACH_SECONDS + 1e-3
    assert first / RATE <= start
    shaped = narration_tail.shape(take, RATE, (first, last))
    assert np.all(shaped[last:] == 0.0)
    # Faded out over 30 ms, equal-power: the last sample near silence, the fade's start untouched.
    n = round(narration_tail.FADE_OUT_SECONDS * RATE)
    assert abs(float(shaped[last - 1])) < 0.01
    assert float(shaped[last - n - 1]) == pytest.approx(float(take[last - n - 1]))
    # The gate: the untrimmed take shows the hiss after its last word, the trimmed one nothing.
    after = narration_tail.last_word_end(take, RATE, words, "Stop here.") + narration_tail.RELEASE_SECONDS
    [burst] = narration_tail.tail_bursts(take, RATE, after=after, until=len(take) / RATE, speech=take)
    assert burst.milliseconds >= 60 and burst.over_db >= narration_tail.BURST_DB
    assert narration_tail.tail_bursts(shaped, RATE, after=after, until=len(take) / RATE, speech=take) == []


def _silence(seconds: float) -> np.ndarray:
    return np.zeros(round(seconds * RATE), np.float32)


#: What a speech-to-text end of the last word is early by, in the cases measured on #3088 (27 to 105 ms cut).
EARLY = 0.10


def _release(ending: str) -> np.ndarray:
    if ending == "s":
        # "source", "us": a final sibilant at speech level, straight after the voice.
        return _sibilant(0.16, seed=21, level=0.3)
    if ending == "t":
        # "act": a 20 ms closure, then the plosive's burst.
        return np.concatenate([_silence(0.02), _sibilant(0.05, seed=22, level=0.35)])
    # "look": a 25 ms closure, then a broader burst.
    return np.concatenate([_silence(0.025), (0.35 * _band_noise(0.06, 1800, 8000, 23)).astype(np.float32)])


@pytest.mark.parametrize("ending", ["s", "t", "k"])
def test_the_last_word_keeps_its_unvoiced_release_past_an_early_heard_end(ending: str) -> None:
    tail = _release(ending)
    take, start, end = _take(np.concatenate([tail, _silence(0.3)]))
    release_end = end + len(tail) / RATE
    first, last = narration_tail.kept_span(take, RATE, _words(start, end - EARLY), "Stop here.")
    # The release is kept whole (to the 10 ms frame) and the fade out starts after it, never inside it.
    fade_start = last - round(narration_tail.FADE_OUT_SECONDS * RATE)
    assert fade_start >= round((release_end - narration_tail.FRAME_SECONDS) * RATE)
    assert last / RATE <= release_end + narration_tail.FADE_OUT_SECONDS + narration_tail.FRAME_SECONDS + 1e-3
    shaped = narration_tail.shape(take, RATE, (first, last))
    upto = round((release_end - narration_tail.FRAME_SECONDS) * RATE)
    assert np.array_equal(shaped[round(end * RATE) : upto], take[round(end * RATE) : upto])


@pytest.mark.parametrize("ending", ["s", "t", "k"])
def test_the_kept_unvoiced_release_never_refuses_the_render(tmp_path: Path, ending: str) -> None:
    tail = _release(ending)
    take, start, end = _take(np.concatenate([tail, _silence(0.3)]))
    path = _write(tmp_path / "a.wav", take)
    stem = stitch.stitch(
        [stitch.Segment("a", path, 0.5, "Stop here.", _words(start, end - EARLY))],
        duration=0.5 + len(take) / RATE + 0.5,
        out_path=str(tmp_path / "stem.wav"),
    )
    # The gate listens past the kept release: the word's own s, t or k is no burst.
    assert stem.placements[0].tail == ()


def test_a_leaked_onset_after_a_gap_is_still_dropped_past_an_early_heard_end() -> None:
    leaked = _sibilant(0.15, seed=24, level=0.35)
    take, start, end = _take(np.concatenate([_silence(0.06), leaked, _silence(0.2)]))
    _first, last = narration_tail.kept_span(take, RATE, _words(start, end - EARLY), "Stop here.")
    # Kept to the voice and its fade, never into the onset that follows the pause.
    assert last / RATE <= end + narration_tail.FADE_OUT_SECONDS + narration_tail.FRAME_SECONDS + 1e-3


def test_a_quiet_hiss_glued_to_the_last_word_is_not_kept_as_its_release() -> None:
    take, start, end = _take(_sibilant(0.25, seed=25, level=0.08))
    _first, last = narration_tail.kept_span(take, RATE, _words(start, end), "Stop here.")
    assert last / RATE <= end + narration_tail.FADE_OUT_SECONDS + narration_tail.FRAME_SECONDS + 1e-3


def test_a_first_word_that_starts_unvoiced_keeps_its_onset() -> None:
    # "Seven": 120 ms of its S before the voice, the heard start late, at the voice.
    onset = _sibilant(0.12, seed=26, level=0.3)
    lead = 0.2
    take = np.concatenate([_silence(lead), onset, _voiced(1.2, 3), _silence(0.2)])
    voice = lead + len(onset) / RATE
    first, _last = narration_tail.kept_span(
        take, RATE, (("Seven", voice, voice + 0.5), ("sins.", voice + 0.6, voice + 1.2)), "Seven sins."
    )
    # The onset is kept and the fade in sits before it, never inside it.
    assert first + round(narration_tail.FADE_IN_SECONDS * RATE) <= round((lead + narration_tail.FRAME_SECONDS) * RATE)


def test_a_take_without_known_words_keeps_its_unvoiced_end_and_drops_a_leaked_onset() -> None:
    # #3205 reopened: a final "s" glued to the voice is kept as the heard path keeps it, never cut at the voice.
    glued = _sibilant(0.16, seed=3, level=0.3)
    take, _start, end = _take(np.concatenate([glued, _silence(0.3)]))
    _first, last = narration_tail.kept_span(take, RATE, None, "Stop here.")
    release_end = end + len(glued) / RATE
    assert last - round(narration_tail.FADE_OUT_SECONDS * RATE) >= round(
        (release_end - narration_tail.FRAME_SECONDS) * RATE
    )
    # A sound after a pause (the next sentence's onset) is still dropped.
    leaked = np.concatenate([_silence(0.06), _sibilant(0.15, seed=24, level=0.35), _silence(0.2)])
    take, _start, end = _take(leaked)
    _first, last = narration_tail.kept_span(take, RATE, None, "Stop here.")
    assert last / RATE <= end + narration_tail.FADE_OUT_SECONDS + narration_tail.FRAME_SECONDS + 1e-3


def test_a_last_word_heard_wrong_never_cuts_into_the_voice() -> None:
    take, start, end = _take(np.zeros(round(0.3 * RATE), np.float32))
    # Speech-to-text heard the take stop early on a word that is not the text's last: the voice is kept whole.
    early = (("Stop", start, start + 0.3),)
    _first, last = narration_tail.kept_span(take, RATE, early, "Stop here.")
    assert last / RATE >= end - 0.02


def test_equal_power_fades_in_and_out() -> None:
    flat = np.full(RATE // 2, 0.5, np.float32)
    shaped = narration_tail.shape(flat, RATE)
    n_in, n_out = round(narration_tail.FADE_IN_SECONDS * RATE), round(narration_tail.FADE_OUT_SECONDS * RATE)
    assert abs(float(shaped[0])) < 0.01 and float(shaped[n_in]) == pytest.approx(0.5)
    assert abs(float(shaped[-1])) < 0.01 and float(shaped[-n_out - 1]) == pytest.approx(0.5)
    # Equal power: half way through the fade out, the level is 1/sqrt(2) of the take's.
    assert float(shaped[len(flat) - n_out // 2]) == pytest.approx(0.5 / np.sqrt(2), abs=0.01)


def test_a_segment_without_its_text_is_placed_whole_as_before(tmp_path: Path) -> None:
    take, _start, _end = _take(_sibilant(0.2, seed=5))
    path = _write(tmp_path / "a.wav", take)
    stem = stitch.stitch([stitch.Segment("a", path, 0.0)], duration=3.0, out_path=str(tmp_path / "stem.wav"))
    placement = stem.placements[0]
    assert placement.kept is None and placement.tail == () and placement.end - placement.first == len(take)


def test_the_words_keep_their_place_and_pace_reads_the_trimmed_take(tmp_path: Path) -> None:
    from app.services.video_studio import mix_check

    take, start, end = _take(_sibilant(0.25, seed=9, level=0.3))
    path = _write(tmp_path / "a.wav", take)
    stem = stitch.stitch(
        [stitch.Segment("a", path, 1.0, "Stop here.", _words(start, end))],
        duration=4.0,
        out_path=str(tmp_path / "s.wav"),
    )
    samples, _rate = read_wav(stem.path)
    # The segment keeps its length and its place: the words are where the take says.
    assert stem.placements[0].first == RATE and stem.placements[0].end - stem.placements[0].first == len(take)
    [pace] = mix_check.narration_pace(samples, RATE, stem.spans(), {"a": "Stop here."}, {"a": 1.0})
    assert pace.voiced is not None and pace.voiced[1] <= 1.0 + end + narration_tail.WORD_REACH_SECONDS + 0.03


def test_a_burst_left_after_the_last_word_refuses_the_render() -> None:
    burst = narration_tail.Burst(3.10, 3.35, 14.0)
    stem = stitch.Stem(
        "stem.wav", RATE, 5 * RATE, (stitch.Placement("s2", RATE, 4 * RATE, RATE, False, None, (burst,)),)
    )
    [finding] = render.tail_findings(stem, offset=0.5)
    assert finding.kind == render_checks.VOICE_SEGMENT and finding.severity == render_checks.FAIL
    assert finding.scene_id == "s2" and finding.at == pytest.approx(2.60) and finding.end == pytest.approx(2.85)
    assert finding.data["cause"] == "tail" and "250 ms" in finding.message
    # A scene preview grades its own scene's narration only.
    assert render.tail_findings(stem, scene_id="s1") == []
    assert render.tail_findings(None) == []


@pytest.mark.asyncio
async def test_build_stem_carries_the_text_and_the_words_of_the_take_placed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[stitch.Segment] = []

    def fake_stitch(segments: list[stitch.Segment], **_kw: Any) -> Any:
        seen.extend(segments)
        return SimpleNamespace(absorbed=())

    monkeypatch.setattr(stitch, "stitch", fake_stitch)
    media: Any = SimpleNamespace(
        notes=[],
        paced_words={},
        cued_words={},
        lines=[SimpleNamespace(scene_id="a", text="Stop here."), SimpleNamespace(scene_id="b", text="Seven.")],
        spoken=[
            SimpleNamespace(scene_id="a", path="a.wav", heard_words=(("Stop", 0.1, 0.4), ("here.", 0.5, 0.9))),
            SimpleNamespace(scene_id="b", path="other.wav", heard_words=(("Seven.", 0.1, 0.5),)),
        ],
    )
    plan = SimpleNamespace(narration_starts={"a": 0.0, "b": 2.0}, narration_cues={}, duration=4.0)
    await render.build_stem(plan, {"a": "a.wav", "b": "b.wav"}, tmp_path, media)
    by = {s.scene_id: s for s in seen}
    assert by["a"].text == "Stop here." and by["a"].words == (("Stop", 0.1, 0.4), ("here.", 0.5, 0.9))
    # The words heard belong to another take than the one placed: not used.
    assert by["b"].text == "Seven." and by["b"].words is None
