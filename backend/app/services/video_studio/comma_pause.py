# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The narration voice's own silence after a comma, kept to a natural beat (#3525).

A narration is ONE speech call per line (``voice.synthesize``): no chunk is
joined, so a long silence after a comma inside a take is the speech model's
own pause, which no request parameter controls across providers. The render's
audio check refuses a silence after a comma over
``pause_check.MAX_CLAUSE_PAUSE_SECONDS`` (#3503); a take whose voice left
0.86 s there would be blocked with its words, speed and picture right.

:func:`tighten` writes a laid copy of the take in which each silence after a
comma, a colon, a semicolon or a dash (the words the voice check heard,
aligned on the narration as written: ``pause_check.heard_gaps``) longer than
:data:`KEEP_SECONDS` is brought back to it, by removing samples measured
silent from the middle of that silence. The silence is measured on the take's
voiced runs (``pause_check.voiced_silence``), the very measure the render's
audio check reads: the word times only say where to look, since a
speech-to-text overstates a pause by up to half a second (#3525), so a take
whose real silence is already short is left whole and is not refused. A word is never stretched nor cut, a
gap inside a clause is never touched (that is dead time the check keeps
refusing), and the take in the voice cache is never changed. Each cut is
returned so the render says it in its quality report.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from app.services.video_studio import pause_check

#: The beat kept after a comma (seconds): a natural pause, well under the check's limit.
KEEP_SECONDS = 0.5
#: Silence kept beside each word around a cut (seconds): breath and release are never shaved.
MARGIN_SECONDS = 0.06
#: A cut shorter than this (seconds) is not worth making.
MIN_CUT_SECONDS = 0.05


@dataclass(frozen=True)
class Cut:
    """One silence after a comma brought back to the beat: the two words around it, where it was in the take, and
    how long it was heard and kept (seconds)."""

    before: str
    after: str
    at: float
    heard_seconds: float
    kept_seconds: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "before": self.before,
            "after": self.after,
            "at": round(self.at, 3),
            "heard_seconds": round(self.heard_seconds, 3),
            "kept_seconds": round(self.kept_seconds, 3),
        }

    def sentence(self, scene_id: str) -> str:
        return (
            f'Scene {scene_id}: the voice paused {self.heard_seconds:.2f} s after the comma between "{self.before}" '
            f'and "{self.after}"; the silence was kept to {self.kept_seconds:.2f} s (words untouched).'
        )


@dataclass(frozen=True)
class Tightened:
    """A take laid with its long post-comma silences brought back (:func:`tighten`): its path, its heard words moved
    with it, and each cut made."""

    path: str
    words: tuple[tuple[str, float, float], ...]
    cuts: tuple[Cut, ...]

    @property
    def removed_seconds(self) -> float:
        """How much shorter the laid copy is than the take (seconds): the sum of the cuts."""
        return sum(cut.heard_seconds - cut.kept_seconds for cut in self.cuts)


def _timed(word: Any) -> tuple[str, float, float]:
    if isinstance(word, tuple):
        return str(word[0]), float(word[1]), float(word[2])
    return str(word.text), float(word.start), float(word.end)


@dataclass(frozen=True)
class PlannedCut:
    """One cut to make: the gap the words around it make, the silence measured there on the take's voiced runs
    (``(start, seconds)``), and the sample span ``[begin, end)`` removed."""

    gap: pause_check.HeardGap
    silence: tuple[float, float]
    begin: int
    end: int


def planned_cuts(samples: np.ndarray, rate: int, text: str | None, words: Sequence[Any]) -> list[PlannedCut]:
    """The silences to remove from *samples*: each silence after a comma measured on the take's voiced runs
    (``pause_check.voiced_silence``, the render check's own measure) over :data:`KEEP_SECONDS`, with the sample span
    taken from its middle, at most what brings it to the beat and never within :data:`MARGIN_SECONDS` of a word. A
    gap the word times overstate while the waveform is silent under the beat is never cut."""
    from app.services.video_studio.speech_timing import voiced_runs

    voiced = voiced_runs(samples, rate)
    out: list[PlannedCut] = []
    for gap in pause_check.heard_gaps(text, words):
        if gap.mark != "clause":
            continue
        measured = pause_check.voiced_silence(gap.first, gap.second, voiced)
        if measured is None or measured[1] <= KEEP_SECONDS:
            continue
        start, seconds = measured
        remove = min(seconds - KEEP_SECONDS, seconds - 2 * MARGIN_SECONDS)
        if remove < MIN_CUT_SECONDS:
            continue
        middle = (start + seconds / 2) * rate
        begin = max(0, round(middle - remove * rate / 2))
        out.append(PlannedCut(gap, measured, begin, begin + round(remove * rate)))
    return out


def _moved(at: float, cuts: Sequence[PlannedCut], rate: int) -> float:
    """Time *at* (seconds) in the take once *cuts* are removed: only the part of each cut before *at* comes off, so a
    time the speech-to-text placed inside a removed span lands on the cut point, never before it."""
    point = at * rate
    removed = sum(min(cut.end, point) - cut.begin for cut in cuts if cut.begin < point)
    return at - removed / rate


def tighten(path: str, text: str | None, words: Sequence[Any], out_path: str) -> Tightened | None:
    """The take at *path* with each long silence after a comma brought back to :data:`KEEP_SECONDS`, written to
    *out_path* (32-bit float WAV at the take's rate) with *words* (heard in it, seconds) moved with it; ``None`` when
    nothing is cut (nothing written)."""
    from app.services.video_studio import speech_timing
    from app.services.video_studio.stitch import _FloatWav

    if not text or not words:
        return None
    samples, rate = speech_timing.read_wav(path)
    cuts = planned_cuts(samples, rate, text, words)
    if not cuts:
        return None
    out = _FloatWav(out_path, rate)
    try:
        at = 0
        for cut in cuts:
            out.write(samples[at : cut.begin].astype(np.float32))
            at = cut.end
        out.write(samples[at:].astype(np.float32))
    finally:
        out.close()
    moved: list[tuple[str, float, float]] = []
    for word in words:
        token, start, stop = _timed(word)
        moved.append((token, _moved(start, cuts, rate), _moved(stop, cuts, rate)))
    made = tuple(
        Cut(
            cut.gap.before,
            cut.gap.after,
            cut.silence[0],
            cut.silence[1],
            cut.silence[1] - (cut.end - cut.begin) / rate,
        )
        for cut in cuts
    )
    return Tightened(out_path, tuple(moved), made)
