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

"""A pause inside a sentence of the narration: the voice stopping mid-sentence while the picture moves on (#3503).

A recording scene said in ``narration_cues`` whose cues split ONE sentence
into fragments tied to different steps is laid with silence between them
(``narration_cues.retime``): the viewer hears a broken sentence. Two readings,
one rule:

* :func:`planned_pauses` - the cues as placed (``narration_cues.PlacedCue``):
  the gap between a cue that does not end its sentence and the next one. What
  the pre-render lint reads, before a frame is drawn.
* :func:`heard_pauses` - the words the speech-to-text heard with their times,
  aligned on the narration as written: the silence between two words of one
  sentence. What the render's audio check reads. A speech-to-text's word times
  overstate a silence (a word's end set early, the next word's start late), so
  when the voice's own voiced runs are given the silence is measured on them,
  between the two words, and the word times only say where to look.

A silence between two words with no sentence-final mark (``.`` ``!`` ``?``)
between them is a pause inside a sentence: over :data:`MAX_PAUSE_SECONDS` it is
refused; after a comma, a colon, a semicolon or a dash the voice may breathe,
up to :data:`MAX_CLAUSE_PAUSE_SECONDS` (a list read with short beats passes).

Nothing here names a product or a film: the words come from the narration and
the voice.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import pairwise
from typing import Any

#: The kind of the finding, in the quality check and in the render's audio check.
KIND = "mid_sentence_pause"
#: A silence between two words of one sentence longer than this (seconds) is a broken sentence.
MAX_PAUSE_SECONDS = 0.45
#: After a comma, a colon, a semicolon or a dash, the beat a voice may take (seconds).
MAX_CLAUSE_PAUSE_SECONDS = 0.7
#: The fix every finding names: the sentence on one step, the picture paced to it.
FIX = (
    "tie the whole sentence to one step (its first), and pace the picture to it (trim, idle cut, re-record), "
    "never reword"
)

_SENTENCE_END = frozenset(".!?\u2026")
_CLAUSE_END = frozenset(",:;\u2013\u2014-")
_CLOSERS = "\"'\u201d\u2019)]}\u00bb"
_WORD = re.compile(r"\S+")
_LETTERS = re.compile(r"[^\w]+", re.UNICODE)


@dataclass(frozen=True)
class Pause:
    """One silence inside a sentence: the words around it, where it starts, how long it lasts, what may stand there."""

    scene_id: str
    before: str
    after: str
    at: float
    seconds: float
    #: ``clause``: after a comma, a colon, a semicolon or a dash; ``word``: between two words of one clause.
    boundary: str

    @property
    def allowed(self) -> float:
        return MAX_CLAUSE_PAUSE_SECONDS if self.boundary == "clause" else MAX_PAUSE_SECONDS

    def message(self, source: str, *, scene: bool = True) -> str:
        """The finding's words: the scene (unless *scene* is false: a caller that names it), the two words around
        the gap, its length, what *source* measured it, and the fix."""
        where = "after a comma" if self.boundary == "clause" else "inside a sentence"
        head = f"scene {self.scene_id}: " if scene else ""
        return (
            f'{head}the voice stops {self.seconds:.2f} s {where} between "{self.before}" and '
            f'"{self.after}" ({source}; at most {self.allowed:.2f} s): {FIX}'
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "before": self.before,
            "after": self.after,
            "at": round(self.at, 3),
            "seconds": round(self.seconds, 3),
            "boundary": self.boundary,
            "allowed": self.allowed,
        }


def _mark(word: str) -> str | None:
    """What ends *word* as written: ``sentence``, ``clause`` or ``None`` (a word inside its clause)."""
    stripped = word.rstrip(_CLOSERS)
    if not stripped:
        return None
    last = stripped[-1]
    if last in _SENTENCE_END:
        return "sentence"
    if last in _CLAUSE_END:
        return "clause"
    return None


def _norm(word: str) -> str:
    return _LETTERS.sub("", word.casefold())


def _bare(word: str) -> str:
    return word.strip(".,:;!?\u2026\u2013\u2014-" + _CLOSERS + "\"'(\u201c\u2018[{\u00ab")


def _too_long(pause: Pause) -> bool:
    return pause.seconds > pause.allowed


def planned_pauses(scene_id: str, placed: Sequence[Any]) -> list[Pause]:
    """The pauses inside a sentence between consecutive placed cues (``PlacedCue``: ``text``, ``start``, ``end``) of
    *scene_id* that are over their limit: a cue whose text does not end its sentence, and the next one starting more
    than the limit after it ends."""
    found: list[Pause] = []
    for cue, nxt in zip(placed, list(placed)[1:], strict=False):
        words = _WORD.findall(str(cue.text or ""))
        following = _WORD.findall(str(nxt.text or ""))
        if not words or not following:
            continue
        mark = _mark(words[-1])
        if mark == "sentence":
            continue
        # A measured cue's span runs to the next cue's first word: its last word ends ``tail`` seconds before (#3503).
        said_to = float(cue.end) - float(getattr(cue, "tail", 0.0) or 0.0)
        gap = float(nxt.start) - said_to
        pause = Pause(scene_id, _bare(words[-1]), _bare(following[0]), said_to, gap, mark or "word")
        if _too_long(pause):
            found.append(pause)
    return found


def _timed(word: Any) -> tuple[str, float, float]:
    if isinstance(word, tuple):
        return str(word[0]), float(word[1]), float(word[2])
    return str(word.text), float(word.start), float(word.end)


@dataclass(frozen=True)
class HeardGap:
    """The silence between two consecutive written words of one sentence as the voice said them: the words as
    written (*before* bare of its mark), the mark ending *before* (``clause`` or ``None``), and the two words heard
    (``(text, start, end)``, seconds, on the clock of the words heard)."""

    before: str
    after: str
    mark: str | None
    first: tuple[str, float, float]
    second: tuple[str, float, float]

    @property
    def end(self) -> float:
        """When the first word ends."""
        return self.first[2]

    @property
    def start(self) -> float:
        """When the second word starts."""
        return self.second[1]

    @property
    def seconds(self) -> float:
        """The gap between the two word times (what a speech-to-text reads; it overstates the waveform's)."""
        return self.start - self.end


def heard_gaps(text: str | None, heard: Sequence[Any]) -> list[HeardGap]:
    """Every gap inside a sentence the voice made: *heard* (words with their times, the speech-to-text's) aligned on
    *text* (the narration as written, its punctuation read), each pair of consecutive words matched on two consecutive
    written words with no sentence-final mark between them."""
    written = _WORD.findall(text or "")
    words = sorted((_timed(w) for w in heard), key=lambda w: (w[1], w[2]))
    words = [w for w in words if _norm(w[0])]
    if len(written) < 2 or len(words) < 2:
        return []
    matcher = SequenceMatcher(a=[_norm(w) for w in written], b=[_norm(w[0]) for w in words], autojunk=False)
    heard_at: dict[int, int] = {}
    for block in matcher.get_matching_blocks():
        for k in range(block.size):
            heard_at[block.a + k] = block.b + k
    found: list[HeardGap] = []
    for j in range(len(written) - 1):
        i = heard_at.get(j)
        if i is None or heard_at.get(j + 1) != i + 1:
            continue
        mark = _mark(written[j])
        if mark == "sentence":
            continue
        found.append(HeardGap(_bare(written[j]), _bare(written[j + 1]), mark, words[i], words[i + 1]))
    return found


def voiced_silence(
    first: tuple[str, float, float], second: tuple[str, float, float], voiced: Sequence[tuple[float, float]]
) -> tuple[float, float] | None:
    """Where the voice is silent between *first* and *second* (two words heard in a row), read on *voiced* (the
    voice's ``speech_timing.voiced_runs``, seconds, on the words' clock): ``(start, seconds)`` of the silence between
    two voiced runs, centred between the middles of the two words, that overlaps the gap between their word times
    most (the longer on a tie), ``(end of first, 0)`` when one voiced run
    covers that gap, ``None`` when no voice is found around the two words or the silence there is not held between
    voice on both sides (the word times stand: a run on one word alone cannot place the silence).

    The word times only say WHERE to look: a speech-to-text overstates a pause and moves between two hearings of
    one take (#3525: 0.92 s heard where the waveform is silent 0.34 s), so the silence is measured whole on the
    waveform, never cut to the words' span. The render's check and ``comma_pause`` read this one measure."""
    low, high = first[1], second[2]
    gap_from, gap_to = sorted((first[2], second[1]))
    after, before = (first[1] + first[2]) / 2, (second[1] + second[2]) / 2
    runs = sorted((s, e) for s, e in voiced if e > s)
    if not any(e > low and s < high for s, e in runs):
        return None
    best: tuple[float, float, float] | None = None
    for (_, end), (start, _) in pairwise(runs):
        # A silence centred between the middles of the two words: their own times may sit off the waveform by tenths
        # of a second, and a silence is never read for two pairs of words.
        if start <= end or not after < (end + start) / 2 < before:
            continue
        overlap = min(start, gap_to) - max(end, gap_from)
        if best is None or (overlap, start - end) > (best[2], best[1]):
            best = (end, start - end, overlap)
    if best is not None:
        return best[0], best[1]
    if any(s <= gap_from and e >= gap_to for s, e in runs):
        return (first[2], 0.0)
    return None


def heard_pauses(
    scene_id: str, text: str | None, heard: Sequence[Any], voiced: Sequence[tuple[float, float]] | None = None
) -> list[Pause]:
    """The pauses inside a sentence the voice made, over their limit: *heard* (words with their times, the
    speech-to-text's) aligned on *text* (the narration as written, its punctuation read), and the silence between two
    consecutive words matched on two consecutive written words with no sentence-final mark between them. With
    *voiced* (the voice's voiced runs, on the words' clock) the silence is the waveform's between the two words, not
    the gap between their word times, which overstates it."""
    found: list[Pause] = []
    for heard_gap in heard_gaps(text, heard):
        at, gap = heard_gap.end, heard_gap.seconds
        measured = voiced_silence(heard_gap.first, heard_gap.second, voiced) if voiced is not None else None
        if measured is not None:
            at, gap = measured
        pause = Pause(scene_id, heard_gap.before, heard_gap.after, at, gap, heard_gap.mark or "word")
        if _too_long(pause):
            found.append(pause)
    return found
