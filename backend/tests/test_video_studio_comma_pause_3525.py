"""The narration voice's own long silence after a comma (issue #3525).

A narration is one speech call per line: a 0.86 s silence after a comma inside
one take is the voice's own pause. The render lays a copy of the take with
that silence brought back to a natural beat (``comma_pause.tighten``), words
untouched, so the mid-sentence pause check (#3503) passes it; a gap inside a
clause and a short beat are never touched.
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
from app.services.video_studio import (comma_pause, pause_check, render,
                                       speech_timing, voice, voice_check)

RATE = 16000


def _take(tmp_path: Path, plan: list[tuple[str, float]]) -> tuple[str, list[tuple[str, float, float]]]:
    """A WAV whose words are tones and whose gaps are silence: *plan* is ``(word or "", seconds)``."""
    pieces, words, at = [], [], 0.0
    for k, (word, seconds) in enumerate(plan):
        n = round(seconds * RATE)
        if word:
            t = np.arange(n) / RATE
            pieces.append((0.4 * np.sin(2 * np.pi * (220 + 40 * k) * t)).astype(np.float32))
            words.append((word, round(at, 4), round(at + seconds, 4)))
        else:
            pieces.append(np.zeros(n, dtype=np.float32))
        at += seconds
    samples = np.concatenate(pieces)
    path = tmp_path / "take.wav"
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
    fmt = struct.pack("<HHIIHH", 1, 1, RATE, RATE * 2, 2, 16)
    path.write_bytes(
        b"RIFF"
        + struct.pack("<I", 36 + len(pcm))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", 16)
        + fmt
        + b"data"
        + struct.pack("<I", len(pcm))
        + pcm
    )
    return str(path), words


TEXT = "Once deployed, the catalog lists every asset."


def _plan(comma_gap: float, beat: float = 0.08) -> list[tuple[str, float]]:
    return [
        ("once", 0.3),
        ("", beat),
        ("deployed", 0.4),
        ("", comma_gap),
        ("the", 0.2),
        ("", beat),
        ("catalog", 0.4),
        ("", beat),
        ("lists", 0.3),
        ("", beat),
        ("every", 0.3),
        ("", beat),
        ("asset", 0.4),
    ]


def test_the_voice_s_long_comma_pause_is_kept_to_the_beat_and_passes_the_check(tmp_path):
    path, words = _take(tmp_path, _plan(0.86))
    [before] = pause_check.heard_pauses("T2b", TEXT, words)
    assert before.boundary == "clause" and round(before.seconds, 2) == 0.86

    out = str(tmp_path / "paced.wav")
    tightened = comma_pause.tighten(path, TEXT, words, out)
    assert tightened is not None
    [cut] = tightened.cuts
    assert (cut.before, cut.after) == ("deployed", "the")
    assert round(cut.heard_seconds, 2) == 0.86
    assert abs(cut.kept_seconds - comma_pause.KEEP_SECONDS) < 0.02
    assert "kept to 0.50 s" in cut.sentence("T2b")
    assert pause_check.heard_pauses("T2b", TEXT, tightened.words) == []

    # Words untouched: each keeps its length, the take shorter by the cut alone.
    for (w0, a0, b0), (w1, a1, b1) in zip(words, tightened.words, strict=True):
        assert w0 == w1 and abs((b0 - a0) - (b1 - a1)) < 1e-6
    original, _ = speech_timing.read_wav(path)
    paced, rate = speech_timing.read_wav(out)
    assert rate == RATE
    assert abs((len(original) - len(paced)) / RATE - (0.86 - cut.kept_seconds)) < 0.002
    # The voiced samples after the cut are the very same, moved.
    assert tightened.words[:2] == tuple(words[:2])
    a, b = round(words[4][1] * RATE), round(words[4][2] * RATE)
    shift = round((words[4][1] - tightened.words[4][1]) * RATE)
    assert np.allclose(original[a:b], paced[a - shift : b - shift], atol=1e-4)


def test_a_comma_list_with_short_beats_is_left_as_it_is(tmp_path):
    path, words = _take(tmp_path, _plan(0.3))
    assert comma_pause.tighten(path, TEXT, words, str(tmp_path / "paced.wav")) is None
    assert not (tmp_path / "paced.wav").exists()
    assert pause_check.heard_pauses("s", TEXT, words) == []


def test_dead_time_inside_a_clause_is_never_shortened_and_still_fails(tmp_path):
    text = "Our inventory comes from the tools that know our estate."
    plan = [
        ("our", 0.2),
        ("", 0.08),
        ("inventory", 0.5),
        ("", 0.08),
        ("comes", 0.3),
        ("", 0.08),
        ("from", 0.3),
        ("", 2.5),
        ("the", 0.2),
        ("", 0.08),
        ("tools", 0.3),
        ("", 0.08),
        ("that", 0.2),
        ("", 0.08),
        ("know", 0.3),
        ("", 0.08),
        ("our", 0.2),
        ("", 0.08),
        ("estate", 0.4),
    ]
    path, words = _take(tmp_path, plan)
    assert comma_pause.tighten(path, text, words, str(tmp_path / "paced.wav")) is None
    [pause] = pause_check.heard_pauses("profile", text, words)
    assert pause.boundary == "word" and round(pause.seconds, 2) == 2.5


def test_a_cut_never_reaches_into_the_words_around_it(tmp_path):
    path, words = _take(tmp_path, _plan(1.69))
    samples, _ = speech_timing.read_wav(path)
    [cut] = comma_pause.planned_cuts(samples, RATE, TEXT, words)
    gap, begin, end = cut.gap, cut.begin, cut.end
    margin = comma_pause.MARGIN_SECONDS * RATE
    assert begin >= words[1][2] * RATE + margin - 1
    assert end <= words[2][1] * RATE - margin + 1
    assert np.abs(samples[begin:end]).max() == 0.0
    assert abs((gap.seconds - (end - begin) / RATE) - comma_pause.KEEP_SECONDS) < 0.002


def _spoken(path: str, words: list[tuple[str, float, float]], duration: float) -> voice_check.SpokenSegment:
    attempt = voice_check.Attempt("alloy", "same", path, duration, words=tuple(words), heard_digest="d")
    return voice_check.SpokenSegment("T2b", path, duration, voice_check.PASSED, attempts=[attempt])


def test_the_plan_is_timed_on_the_paced_take_the_stem_lays(tmp_path: Path) -> None:
    # Review of #3527: the plan (voice length, reveals, subtitles, ducking) must be timed on the take the stem lays,
    # so the take is paced when it is placed, before the timeline is planned, never after.
    path, words = _take(tmp_path, _plan(0.86))
    duration = len(speech_timing.read_wav(path)[0]) / RATE
    media = render._Media()
    media.lines = [voice.Line("T2b", TEXT, None, None)]
    render._place_narration(media, _spoken(path, words, duration), forced=False, workdir=tmp_path)

    laid = media.voice_paths["T2b"]
    assert laid != path and laid.endswith("paced-T2b.wav")
    laid_seconds = len(speech_timing.read_wav(laid)[0]) / RATE
    assert abs(media.plan.voices["T2b"].duration - laid_seconds) < 0.002
    assert media.plan.voices["T2b"].duration < duration - 0.3
    assert pause_check.heard_pauses("T2b", TEXT, media.paced_words["T2b"]) == []
    assert any("kept to 0.50 s" in note for note in media.notes)


def test_a_take_with_short_beats_is_placed_and_planned_as_it_is(tmp_path: Path) -> None:
    path, words = _take(tmp_path, _plan(0.3))
    media = render._Media()
    media.lines = [voice.Line("T2b", TEXT, None, None)]
    render._place_narration(media, _spoken(path, words, 2.9), forced=False, workdir=tmp_path)
    assert media.voice_paths == {"T2b": path}
    assert media.plan.voices["T2b"].duration == 2.9 and "T2b" not in media.paced_words


def test_nothing_is_paced_without_the_words_heard_or_the_text(tmp_path):
    path, words = _take(tmp_path, _plan(0.9))
    assert comma_pause.tighten(path, None, words, str(tmp_path / "a.wav")) is None
    assert comma_pause.tighten(path, TEXT, [], str(tmp_path / "b.wav")) is None
