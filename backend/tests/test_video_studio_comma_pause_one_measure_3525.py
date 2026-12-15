"""Issue #3525 (reopened): the mid-sentence pause check and the post-comma compression read ONE measure.

The retest of #3527 on one cue, "Reports, indicators, techniques, and victims all land in one place.", was blocked at
0.92 s and 0.82 s while the waveform was silent 0.34 s and 0.33 s after those commas: the speech-to-text placed
"indicators" in the silence after the word it says, so its word times overstated the pause by half a second and the
voice was not found on both words, the word times stood. The silence is now measured whole on the voice's voiced runs,
the word times saying only where to look, in the render's check and in ``comma_pause`` alike.
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
from app.services.video_studio import (audio_qc, comma_pause, pause_check,
                                       speech_timing)
from app.services.video_studio.speech_timing import voiced_runs

RATE = 16_000
TEXT = "Reports, indicators, techniques, and victims all land in one place."
WORDS = [w.strip(",.").lower() for w in TEXT.split()]


def _said(
    gaps: dict[int, float], word: float = 0.55, beat: float = 0.06, lead: float = 0.4
) -> list[tuple[float, float]]:
    """Where each word is really said: *gaps* the silence after word *i* (the waveform's), *beat* elsewhere."""
    out, t = [], lead
    for i in range(len(WORDS)):
        out.append((t, t + word))
        t += word + gaps.get(i, beat)
    return out


def _voice(said: list[tuple[float, float]], tail: float = 1.0) -> np.ndarray:
    samples = np.zeros(round((said[-1][1] + tail) * RATE), dtype=np.float32)
    for k, (start, end) in enumerate(said):
        a, b = round(start * RATE), round(end * RATE)
        t = np.arange(b - a) / RATE
        samples[a:b] = 0.3 * np.sin(2 * np.pi * (200.0 + 20 * k) * t)
    return samples


def _misheard(said: list[tuple[float, float]]) -> list[tuple[str, float, float]]:
    """The retest's transcription: "Reports" heard ending 0.1 s early and "indicators" starting 0.5 s late, inside
    the word as said, so the word times read 0.6 s more pause after "Reports" than the waveform's silence."""
    out = [(w, a, b) for w, (a, b) in zip(WORDS, said, strict=True)]
    (w0, a0, b0), (w1, a1, b1) = out[0], out[1]
    out[0] = (w0, a0, b0 - 0.1)
    out[1] = (w1, a1 + 0.5, b1)
    return out


def _wav(tmp_path: Path, samples: np.ndarray) -> str:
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
    return str(path)


def test_the_list_short_c_take_is_not_refused_when_the_words_are_heard_in_the_silence() -> None:
    said = _said({0: 0.34, 1: 0.33, 2: 0.30})
    heard = _misheard(said)
    assert heard[1][1] - heard[0][2] > 0.9  # the word times alone read past the limit
    assert len(pause_check.heard_pauses("c", TEXT, heard)) >= 1
    voiced = voiced_runs(_voice(said), RATE)
    narration = audio_qc.Narration("c", TEXT, 0.0, said[-1][1] + 1.0)
    assert audio_qc.mid_sentence_pauses({"c": heard}, [narration], voiced) == []


def test_the_measure_is_the_waveform_s_silence_within_twenty_milliseconds() -> None:
    said = _said({0: 0.34, 1: 0.33})
    heard = _misheard(said)
    voiced = voiced_runs(_voice(said), RATE)
    measured = pause_check.voiced_silence(heard[0], heard[1], voiced)
    assert measured is not None
    at, seconds = measured
    assert abs(seconds - 0.34) <= 0.02
    assert abs(at - said[0][1]) <= 0.02


def test_real_dead_time_after_a_comma_is_still_refused_whatever_the_word_times() -> None:
    said = _said({0: 1.1})
    heard = _misheard(said)
    voiced = voiced_runs(_voice(said), RATE)
    narration = audio_qc.Narration("c", TEXT, 0.0, said[-1][1] + 1.0)
    [finding] = audio_qc.mid_sentence_pauses({"c": heard}, [narration], voiced)
    assert (finding.data["before"], finding.data["after"]) == ("Reports", "indicators")
    assert abs(finding.data["seconds"] - 1.1) <= 0.02


def test_the_compression_leaves_a_short_real_silence_whole(tmp_path: Path) -> None:
    said = _said({0: 0.34, 1: 0.33, 2: 0.30})
    path = _wav(tmp_path, _voice(said))
    assert comma_pause.tighten(path, TEXT, _misheard(said), str(tmp_path / "paced.wav")) is None


def test_a_long_real_silence_is_kept_to_the_beat_whatever_the_word_times_say(tmp_path: Path) -> None:
    said = _said({0: 0.92})
    words = [(w, a, b) for w, (a, b) in zip(WORDS, said, strict=True)]
    # Word times that overstate the silence (0.5 s more) and one that understates it: the cut is the waveform's.
    for skew in (0.25, -0.1):
        heard = list(words)
        heard[0] = (words[0][0], words[0][1], words[0][2] - skew)
        heard[1] = (words[1][0], words[1][1] + skew, words[1][2])
        out = str(tmp_path / f"paced-{skew}.wav")
        tightened = comma_pause.tighten(_wav(tmp_path, _voice(said)), TEXT, heard, out)
        assert tightened is not None
        [cut] = tightened.cuts
        assert abs(cut.heard_seconds - 0.92) <= 0.02
        assert abs(cut.kept_seconds - comma_pause.KEEP_SECONDS) <= 0.01
        paced, _ = speech_timing.read_wav(out)
        voiced = voiced_runs(paced, RATE)
        narration = audio_qc.Narration("c", TEXT, 0.0, len(paced) / RATE)
        # The laid copy, heard with the moved words, passes the check on the same measure.
        assert audio_qc.mid_sentence_pauses({"c": list(tightened.words)}, [narration], voiced) == []


def test_a_word_heard_inside_the_cut_lands_on_the_cut_point_not_before_the_previous_word(tmp_path: Path) -> None:
    said = _said({0: 0.92})
    heard = [(w, a, b) for w, (a, b) in zip(WORDS, said, strict=True)]
    # "indicators" heard 0.3 s early, inside the silence the waveform measures (and the cut removes).
    heard[1] = (heard[1][0], said[1][0] - 0.3, said[1][1])
    tightened = comma_pause.tighten(_wav(tmp_path, _voice(said)), TEXT, heard, str(tmp_path / "paced.wav"))
    assert tightened is not None
    [cut] = comma_pause.planned_cuts(_voice(said), RATE, TEXT, heard)
    assert cut.begin / RATE < heard[1][1] < cut.end / RATE
    moved = tightened.words
    assert abs(moved[1][1] - cut.begin / RATE) <= 1e-6
    assert moved[1][1] >= moved[0][2]
    # The word after the cut still moves by the whole cut.
    assert abs((heard[2][1] - moved[2][1]) - (cut.end - cut.begin) / RATE) <= 1e-6
