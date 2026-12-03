"""The heard mid-sentence pause is measured on the voice, not on the speech-to-text's word times (issue #3524).

A speech-to-text sets a word's end early and the next word's start late: the
gap between its word times overstates the silence the voice made by 0.07 to
0.28 s. The render's audio check reads the silence on the voice stem's voiced
runs between the two words; a list read with comma beats under the limit
passes, a long comma beat and a stop inside a sentence are still refused.
"""

from __future__ import annotations

from itertools import pairwise

import numpy as np

from app.services.video_studio import audio_qc, pause_check
from app.services.video_studio.speech_timing import voiced_runs

RATE = 16_000
TEXT = "Rank by severity, likelihood, and exposure on every asset."


def _voice(words: list[tuple[float, float]], seconds: float) -> np.ndarray:
    """A voice stem: a tone where each word is said, silence elsewhere."""
    samples = np.zeros(round(seconds * RATE), dtype=np.float32)
    for start, end in words:
        a, b = round(start * RATE), round(end * RATE)
        t = np.arange(b - a) / RATE
        samples[a:b] = 0.3 * np.sin(2 * np.pi * 220.0 * t)
    return samples


def _said(gaps: dict[int, float], word: float = 0.35, beat: float = 0.06) -> list[tuple[float, float]]:
    out, t = [], 0.5
    for i in range(len(TEXT.split())):
        out.append((t, t + word))
        t += word + gaps.get(i, beat)
    return out


def _heard(said: list[tuple[float, float]], overstate: dict[int, float]) -> list[audio_qc.HeardWord]:
    """The speech-to-text's words: each one's end pulled early and the next one's start pushed late around a gap."""
    words = [w.strip(".,").lower() for w in TEXT.split()]
    out = []
    for i, (start, end) in enumerate(said):
        early = overstate.get(i, 0.0) / 2
        late = overstate.get(i - 1, 0.0) / 2
        out.append(audio_qc.HeardWord(words[i], start + late, end - early))
    return out


def _check(
    gaps: dict[int, float], overstate: dict[int, float]
) -> tuple[list[audio_qc.HeardWord], list[tuple[float, float]], audio_qc.Narration]:
    said = _said(gaps)
    voiced = voiced_runs(_voice(said, said[-1][1] + 1.0), RATE)
    heard = _heard(said, overstate)
    narration = audio_qc.Narration("list", TEXT, 0.0, said[-1][1] + 1.0)
    return heard, voiced, narration


def test_comma_beats_under_the_limit_pass_when_the_word_times_overstate_them() -> None:
    # Waveform beats 0.60 s and 0.44 s after the commas; the transcription says 0.74 s and 0.72 s.
    heard, voiced, narration = _check({2: 0.60, 3: 0.44}, {2: 0.14, 3: 0.28})
    gaps = {(w.text, n.text): round(n.start - w.end, 2) for w, n in pairwise(heard)}
    assert gaps[("severity", "likelihood")] == 0.74 and gaps[("likelihood", "and")] == 0.72
    # Read on the word times alone, both commas are refused.
    assert len(pause_check.heard_pauses("list", TEXT, heard)) == 2
    assert audio_qc.mid_sentence_pauses({"list": heard}, [narration], voiced) == []


def test_the_heard_gap_is_within_fifty_milliseconds_of_the_voiced_silence() -> None:
    heard, voiced, _ = _check({2: 0.80, 3: 0.95}, {2: 0.20, 3: 0.25})
    pauses = {p.before: p for p in pause_check.heard_pauses("list", TEXT, heard, voiced)}
    assert abs(pauses["severity"].seconds - 0.80) <= 0.05
    assert abs(pauses["likelihood"].seconds - 0.95) <= 0.05


def test_a_one_second_comma_beat_is_still_refused() -> None:
    heard, voiced, narration = _check({2: 1.0}, {2: 0.2})
    [finding] = audio_qc.mid_sentence_pauses({"list": heard}, [narration], voiced)
    assert finding.kind == pause_check.KIND
    assert finding.data["before"] == "severity" and finding.data["boundary"] == "clause"
    assert abs(finding.data["seconds"] - 1.0) <= 0.05


def test_a_stop_inside_a_sentence_is_still_refused() -> None:
    # 3.9 s between "on" and "every": no comma there.
    heard, voiced, narration = _check({6: 3.9}, {6: 0.2})
    [finding] = audio_qc.mid_sentence_pauses({"list": heard}, [narration], voiced)
    assert (finding.data["before"], finding.data["after"]) == ("on", "every")
    assert finding.data["boundary"] == "word"
    assert abs(finding.data["seconds"] - 3.9) <= 0.05


def test_without_voice_around_the_words_the_word_times_stand() -> None:
    heard, _, _ = _check({6: 3.9}, {})
    # Voiced runs that do not reach the words: nothing to measure on, the speech-to-text's gap is read.
    [pause] = pause_check.heard_pauses("list", TEXT, heard, [(100.0, 101.0)])
    assert round(pause.seconds, 2) == 3.9


def test_voice_found_on_one_word_alone_leaves_the_word_times_standing() -> None:
    heard, voiced, _ = _check({6: 3.9}, {})
    on, every = heard[6], heard[7]
    # Only the run of "on" is kept: the run of "every" is not found, the silence cannot be placed on the voice.
    one_sided = [(s, e) for s, e in voiced if e > on.start and s < on.end]
    [pause] = pause_check.heard_pauses("list", TEXT, heard, one_sided)
    assert (pause.before, pause.after) == ("on", "every")
    assert round(pause.seconds, 2) == round(every.start - on.end, 2)
