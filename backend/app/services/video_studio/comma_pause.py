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
silent from the middle of that silence. A word is never stretched nor cut, a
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
#: Loudness frame (seconds) and how far under the take's loud level a frame is silent (dB): ``speech_timing``'s.
_FRAME_SECONDS = 0.01
_SILENCE_DB = 32.0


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


def _silent_frames(samples: np.ndarray, rate: int) -> np.ndarray:
    hop = max(1, round(rate * _FRAME_SECONDS))
    count = len(samples) // hop
    if count == 0:
        return np.zeros(0, dtype=bool)
    frames = samples[: count * hop].astype(np.float64).reshape(count, hop)
    level = 20.0 * np.log10(np.sqrt(np.mean(frames * frames, axis=1)) + 1e-9)
    return level <= float(np.percentile(level, 95)) - _SILENCE_DB


def _longest_silence(silent: np.ndarray, first: int, last: int) -> tuple[int, int] | None:
    """The longest run of silent frames in ``[first, last)``: ``(start, end)`` frame indexes, ``None`` with none."""
    best: tuple[int, int] | None = None
    k = max(0, first)
    last = min(last, len(silent))
    while k < last:
        if not silent[k]:
            k += 1
            continue
        end = k
        while end < last and silent[end]:
            end += 1
        if best is None or end - k > best[1] - best[0]:
            best = (k, end)
        k = end
    return best


def planned_cuts(
    samples: np.ndarray, rate: int, text: str | None, words: Sequence[Any]
) -> list[tuple[pause_check.HeardGap, int, int]]:
    """The silences to remove from *samples*: each post-comma gap heard over :data:`KEEP_SECONDS` with the sample
    span ``[begin, end)`` taken from the middle of its measured silence, at most what brings it to the beat and never
    within :data:`MARGIN_SECONDS` of a word."""
    silent = _silent_frames(samples, rate)
    hop = max(1, round(rate * _FRAME_SECONDS))
    out: list[tuple[pause_check.HeardGap, int, int]] = []
    for gap in pause_check.heard_gaps(text, words):
        if gap.mark != "clause" or gap.seconds <= KEEP_SECONDS:
            continue
        run = _longest_silence(silent, int(np.ceil(gap.end / _FRAME_SECONDS)), int(gap.start / _FRAME_SECONDS))
        if run is None:
            continue
        quiet = (run[1] - run[0]) * _FRAME_SECONDS - 2 * MARGIN_SECONDS
        remove = min(gap.seconds - KEEP_SECONDS, quiet)
        if remove < MIN_CUT_SECONDS:
            continue
        middle = (run[0] + run[1]) * hop / 2
        begin = round(middle - remove * rate / 2)
        out.append((gap, begin, begin + round(remove * rate)))
    return out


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
        for _gap, begin, end in cuts:
            out.write(samples[at:begin].astype(np.float32))
            at = end
        out.write(samples[at:].astype(np.float32))
    finally:
        out.close()
    moved: list[tuple[str, float, float]] = []
    for word in words:
        token, start, stop = _timed(word)
        shift = sum((end - begin) / rate for _gap, begin, end in cuts if begin / rate < start)
        moved.append((token, start - shift, stop - shift))
    made = tuple(
        Cut(gap.before, gap.after, gap.end, gap.seconds, gap.seconds - (end - begin) / rate) for gap, begin, end in cuts
    )
    return Tightened(out_path, tuple(moved), made)
