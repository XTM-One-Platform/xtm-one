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

"""Narration cues of a recording scene: each sentence on the step of the take it describes (#3371).

A recording scene may say its narration as ``narration_cues``, a list of
``{text, at_step | at_seconds, align}``. The voice says them as one line (the
scene's ``narration`` is their texts joined, one speech pass, its prosody
kept); this module says where each cue belongs in the scene's own timeline:

* :func:`step_windows` - when each step of the take is on screen in the scene
  (after its trim, its pauses compressed or cut, its speed): from the moment
  its element shows (``ta``, else ``t0``) to the next step's.
* :func:`place` - each cue at its anchor (``align: start`` starts on it,
  ``end`` ends on it), never before the cue before it is said: a cue pushed
  late is an overrun, said with its seconds and the step it collides with.
* :func:`cue_lengths` - each cue's share of the spoken line: the measured
  voice split by the cues' paced lengths, else paced.

Nothing here reads what the words mean or names a product: anchors come from
the take's own action log.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

#: The pause the placement keeps between two cues, in seconds.
CUE_GAP = 0.15
#: An overrun under this is not said (the voice's own breath).
OVERRUN_TOLERANCE = 0.3


@dataclass(frozen=True)
class StepWindow:
    """One step of a take as a scene plays it: on screen from ``start`` to ``end``, seconds of the scene."""

    step: int
    action: str
    label: str | None
    start: float
    end: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "action": self.action,
            "label": self.label,
            "on_screen_from": round(self.start, 3),
            "on_screen_to": round(self.end, 3),
        }


@dataclass(frozen=True)
class PlacedCue:
    """One cue as the voice says it, seconds of the scene: its anchor, its span, how late it is."""

    index: int
    text: str
    step: int | None
    anchor: float | None
    start: float
    end: float
    #: Seconds it starts (``align: start``) or ends (``align: end``) after its anchor; 0 on time.
    overrun: float = 0.0
    #: The index of the cue before it, still being said when this one should start (the one it collides with).
    collides_with: int | None = None
    #: ``start``: the cue starts on its anchor; ``end``: it ends there (what the sync check compares).
    align: str = "start"
    #: Seconds of the take's own silence after its last word kept in its span (a measured length runs to the next
    #: cue's first word); 0 for a paced length. ``end - tail`` is where the voice stops saying it (#3503).
    tail: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "index": self.index,
            "step": self.step,
            "anchor": None if self.anchor is None else round(self.anchor, 3),
            "start": round(self.start, 3),
            "end": round(self.end, 3),
        }
        if self.overrun > 0:
            out["overrun"] = round(self.overrun, 3)
            out["collides_with"] = self.collides_with
        return out


def _shown_at(event: dict) -> float:
    return float(event.get("ta", event.get("t0") or 0.0) or 0.0)


def step_windows(
    events: Sequence[dict[str, Any]],
    inverse: Callable[[float], float],
    length: float,
    *,
    kept: tuple[float, float] | None = None,
) -> list[StepWindow]:
    """When each step of *events* (a take's action log) is on screen in a scene of *length* seconds whose time map
    reads back with *inverse* (recording seconds -> scene seconds): the steps the take skipped left out, and the
    steps shown outside *kept* (the recording interval the scene plays, after its trim) too: a trimmed step never
    anchors a cue nor enters the sync check."""
    lo, hi = kept if kept is not None else (float("-inf"), float("inf"))
    shown = sorted(
        (
            (
                int(event["step"]),
                str(event.get("action") or ""),
                event.get("label"),
                max(0.0, inverse(_shown_at(event))),
            )
            for event in events
            if isinstance(event.get("step"), int) and event.get("ok", True) and lo <= _shown_at(event) <= hi
        ),
        key=lambda row: (row[3], row[0]),
    )
    windows: list[StepWindow] = []
    for index, (step, action, label, start) in enumerate(shown):
        end = shown[index + 1][3] if index + 1 < len(shown) else length
        start = min(start, length)
        windows.append(
            StepWindow(step, action, label if isinstance(label, str) else None, start, max(start, min(end, length)))
        )
    return windows


def anchor_of(cue: Any, windows: Sequence[StepWindow]) -> float | None:
    """The scene second *cue* is tied to: its ``at_seconds``, else the time its ``at_step`` shows; ``None`` for a step
    the take does not have (or skipped)."""
    if getattr(cue, "at_seconds", None) is not None:
        return float(cue.at_seconds)
    step = getattr(cue, "at_step", None)
    for window in windows:
        if window.step == step:
            return window.start
    return None


def cue_lengths(paced: Sequence[float], spoken: float | None) -> list[float]:
    """How long each cue is said: the measured line (*spoken* seconds) split in proportion to each cue's *paced*
    length, else each paced."""
    own = [max(0.0, float(length)) for length in paced]
    total = sum(own)
    if not spoken or total <= 0:
        return own
    return [spoken * length / total for length in own]


def cue_spans(take_path: str, texts: Sequence[str]) -> list[tuple[float, float, float]] | None:
    """Where each cue of *texts* is said in the one take at *take_path*: ``(its first word, its last word's end, the
    next cue's first word)``, the last cue's third value its last word's end, seconds of the take; ``None`` when the
    take cannot be read or its words not laid out.

    The words are read off the voice itself (``speech_timing.measured_words`` over its voiced runs, the text's clause
    breaks on its pauses): the same measure the planner's lengths (:func:`measured_lengths`) and the stem's cuts
    (:func:`retime`) read, so both agree to the sample.
    """
    from app.services.video_studio import speech_timing

    try:
        samples, rate = speech_timing.read_wav(take_path)
    except (OSError, ValueError):
        return None
    counts = [len(speech_timing.tokens(text)) for text in texts]
    words = speech_timing.measured_words(" ".join(texts), speech_timing.voiced_runs(samples, rate))
    if not words or len(words) != sum(counts) or any(count == 0 for count in counts):
        return None
    firsts, lasts, at = [], [], 0
    for count in counts:
        firsts.append(words[at].start)
        lasts.append(words[at + count - 1].end)
        at += count
    return [(firsts[k], lasts[k], firsts[k + 1] if k + 1 < len(firsts) else lasts[k]) for k in range(len(firsts))]


def cue_bounds(take_path: str, texts: Sequence[str]) -> list[tuple[float, float]] | None:
    """Where each cue of *texts* is said in the one take at *take_path*: ``(its first word, the next cue's first word)``,
    the last to its last word, seconds of the take; ``None`` when the take cannot be read or its words not laid out
    (:func:`cue_spans`)."""
    spans = cue_spans(take_path, texts)
    return None if spans is None else spans_to_bounds(spans)


def spans_to_bounds(spans: Sequence[tuple[float, float, float]]) -> list[tuple[float, float]]:
    """``(first word, next cue's first word)`` of each cue span (:func:`cue_spans`)."""
    return [(first, following) for first, _last, following in spans]


def spans_to_tails(spans: Sequence[tuple[float, float, float]]) -> tuple[float, ...]:
    """The silence each cue's measured length keeps after its last word (:attr:`PlacedCue.tail`)."""
    return tuple(max(0.0, following - last) for _first, last, following in spans)


def measured_cues(take_path: str, texts: Sequence[str]) -> tuple[tuple[float, ...], tuple[float, ...]] | None:
    """Each cue's measured length (:func:`measured_lengths`) and the silence it keeps after its last word, one read of
    the take."""
    spans = cue_spans(take_path, texts)
    if spans is None:
        return None
    return tuple(max(0.0, b - a) for a, b in spans_to_bounds(spans)), spans_to_tails(spans)


def measured_lengths(take_path: str, texts: Sequence[str]) -> tuple[float, ...] | None:
    """How long each cue holds in the take: from its first word to the next cue's (its own pause kept), the last to its
    last word (:func:`cue_bounds`)."""
    bounds = cue_bounds(take_path, texts)
    return None if bounds is None else tuple(max(0.0, b - a) for a, b in bounds)


@dataclass(frozen=True)
class LaidPiece:
    """One cue's piece of a take as :func:`retime` lays it: take seconds ``take_from`` to ``take_to``, played
    ``shift`` seconds later than in the take (seconds of the laid take: ``take_from + shift`` onwards)."""

    take_from: float
    take_to: float
    shift: float

    def as_dict(self) -> dict[str, float]:
        return {
            "from": round(self.take_from, 3),
            "to": round(self.take_to, 3),
            "at": round(self.take_from + self.shift, 3),
        }


def _shifts(bounds: Sequence[tuple[float, float]], starts: Sequence[float]) -> list[float]:
    shifts = [max(0.0, (starts[k] - starts[0]) - (bounds[k][0] - bounds[0][0])) for k in range(len(bounds))]
    # Each shift at least the one before: a cue never moves back into the one before it.
    for k in range(1, len(shifts)):
        shifts[k] = max(shifts[k], shifts[k - 1])
    return shifts


def _cut_seconds(bounds: Sequence[tuple[float, float]]) -> list[float]:
    """Where each cue's piece starts in the take: in the pause before its first word, half-way back to the word
    before it (the first at 0)."""
    return [0.0] + [bounds[k][0] - min(0.12, (bounds[k][0] - bounds[k - 1][0]) / 2) for k in range(1, len(bounds))]


def laid_pieces(
    bounds: Sequence[tuple[float, float]], starts: Sequence[float], take_seconds: float
) -> list[LaidPiece] | None:
    """How :func:`retime` lays a take of *take_seconds* whose cues are said at *bounds* (:func:`cue_bounds`) so each
    lands on its placed start (*starts*): each piece and the silence put before it. What a player that plays the
    take itself (the editor's preview) follows to say each cue where the render says it; ``None`` when the cues
    and the starts do not match."""
    if not bounds or len(bounds) != len(starts):
        return None
    shifts = _shifts(bounds, starts)
    cuts = [*_cut_seconds(bounds), max(take_seconds, bounds[-1][1])]
    return [LaidPiece(cuts[k], cuts[k + 1], shifts[k]) for k in range(len(bounds))]


def retime(take_path: str, texts: Sequence[str], starts: Sequence[float], out_path: str) -> list[float] | None:
    """The take at *take_path* written to *out_path* with silence put before each cue, so cue *k*'s first word is
    ``starts[k] - starts[0]`` seconds after the first cue's: one take, one prosody, each cue on its step. Answers the
    shift each cue's samples moved by (seconds), what moves the words heard in it; ``None``: written as is."""
    import shutil

    import numpy as np
    from app.services.video_studio import speech_timing
    from app.services.video_studio.stitch import _FloatWav

    bounds = cue_bounds(take_path, texts)
    if bounds is None or len(bounds) != len(starts):
        shutil.copyfile(take_path, out_path)
        return None
    samples, rate = speech_timing.read_wav(take_path)
    shifts = _shifts(bounds, starts)
    cuts = [0] + [round(cut * rate) for cut in _cut_seconds(bounds)[1:]]
    cuts.append(len(samples))
    out = _FloatWav(out_path, rate)
    try:
        written = 0
        for k in range(len(bounds)):
            begin = cuts[k] + round(shifts[k] * rate)
            out.write(np.zeros(max(0, begin - written), dtype=np.float32))
            written = max(written, begin)
            piece = samples[cuts[k] : cuts[k + 1]].astype(np.float32)
            out.write(piece)
            written += len(piece)
    finally:
        out.close()
    return shifts


def shifted_words(
    words: Sequence[tuple[str, float, float]], bounds_firsts: Sequence[float], shifts: Sequence[float]
) -> tuple[tuple[str, float, float], ...]:
    """*words* heard in a take, moved as :func:`retime` moved the cue each falls in (by its first word's time)."""
    out = []
    for word, a, b in words:
        k = max((i for i, first in enumerate(bounds_firsts) if a >= first - 0.12), default=0)
        out.append((word, a + shifts[k], b + shifts[k]))
    return tuple(out)


def place(
    cues: Sequence[Any],
    anchors: Sequence[float | None],
    lengths: Sequence[float],
    *,
    earliest: float = 0.0,
    gap: float = CUE_GAP,
    tails: Sequence[float] | None = None,
) -> list[PlacedCue]:
    """Each cue at its anchor, in order, never overlapping the cue before it (:data:`CUE_GAP` apart), the first never
    before *earliest* (the narration of the scene before, the transition in).

    ``align: start`` starts the cue on its anchor, ``end`` ends it there. A cue
    with no anchor follows the one before it. A cue the one before still covers
    starts as soon as that one ends: it is late by :attr:`PlacedCue.overrun`
    seconds and collides with that cue. *tails*: the silence each measured length keeps after its last word
    (:attr:`PlacedCue.tail`).
    """
    placed: list[PlacedCue] = []
    cursor = max(0.0, earliest)
    for index, (cue, anchor, length) in enumerate(zip(cues, anchors, lengths, strict=True)):
        align = getattr(cue, "align", "start")
        wanted = cursor if anchor is None else (anchor - length if align == "end" else anchor)
        start = max(wanted, cursor + (gap if placed else 0.0), 0.0)
        overrun = max(0.0, start - wanted) if anchor is not None else 0.0
        late = overrun > OVERRUN_TOLERANCE
        placed.append(
            PlacedCue(
                index,
                str(cue.text),
                getattr(cue, "at_step", None),
                anchor,
                start,
                start + length,
                overrun if late else 0.0,
                placed[-1].index if late and placed else None,
                "end" if align == "end" else "start",
                min(length, max(0.0, float(tails[index]))) if tails is not None and index < len(tails) else 0.0,
            )
        )
        cursor = start + length
    return placed


class CuePacer:
    """Narration-paced recording (#3390): a take recorded with its scene's cues holds before a cue's step until the cue
    before it is said, so each step lands when its cue is spoken instead of the voice overrunning the picture.

    The cue's spoken length is the paced estimate the planner uses before a voice exists
    (``timeline.estimate_narration_seconds``) at the scene's speed; the hold is logged on the step's event as
    ``cue_hold`` ``[start, end]`` (seconds of the take), which the planner keeps as footage (never an idle pause it
    compresses or cuts).
    """

    def __init__(self, cues: Sequence[Any], speed: float | None) -> None:
        from app.services.video_studio.timeline import \
            estimate_narration_seconds

        rate = float(speed or 1.0)
        #: ``step -> seconds`` its cue is said for.
        self.lengths = {int(cue.at_step): estimate_narration_seconds(str(cue.text), rate) for cue in cues}
        self._said_until: float | None = None

    def wait_before(self, step: int, now: float) -> float:
        """Seconds the take holds before *step* plays at take second *now*: until the cue said before it ends, when
        *step* carries a cue; 0 otherwise."""
        if step not in self.lengths or self._said_until is None:
            return 0.0
        return max(0.0, self._said_until + CUE_GAP - now)

    def shown(self, step: int, at: float) -> None:
        """*step* showed at take second *at*: its cue is said from then."""
        if step in self.lengths:
            self._said_until = at + self.lengths[step]

    def wait_at_end(self, now: float) -> float:
        """Seconds the take holds at its end so its last cue is said over the picture."""
        return 0.0 if self._said_until is None else max(0.0, self._said_until - now)


#: A word said further than this from the moment its step shows is out of sync with the screen, in seconds.
SYNC_TOLERANCE = 1.5
#: Words a step label is never matched on: grammar, and the words naming a control or an action rather than what
#: it shows ("the Triggers tab" is matched on "triggers").
_FILLER = frozenset(
    {"a", "an", "the", "of", "to", "in", "on", "and", "or", "for", "with", "its", "your", "this", "that", "new"}
    | {"click", "open", "select", "type", "press", "scroll", "hover", "go", "goto", "wait", "show", "see", "view"}
    | {
        "tab",
        "tabs",
        "button",
        "menu",
        "page",
        "link",
        "item",
        "field",
        "panel",
        "section",
        "list",
        "icon",
        "https",
        "http",
        "www",
    }
)


@dataclass(frozen=True)
class SyncSlip:
    """Words of a narration said away from the step whose element they name: ``ahead`` before it shows."""

    scene_id: str
    words: str
    step: int
    spoken_at: float
    shown_at: float

    @property
    def ahead(self) -> bool:
        return self.spoken_at < self.shown_at

    def sentence(self) -> str:
        side = "ahead of" if self.ahead else "behind"
        return (
            f'narration {side} screen: "{self.words}" is said at {self.spoken_at:.1f} s, step {self.step} shows at '
            f"{self.shown_at:.1f} s ({abs(self.spoken_at - self.shown_at):.1f} s {'early' if self.ahead else 'late'}): "
            "tie the sentence to that step (narration_cues with at_step), or move it"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "words": self.words,
            "step": self.step,
            "spoken_at": round(self.spoken_at, 3),
            "shown_at": round(self.shown_at, 3),
            "side": "ahead" if self.ahead else "behind",
        }


def label_words(label: str | None) -> list[str]:
    """The words of a step label it is recognised by when said: lower-cased, split on anything not a letter or a
    digit (a selector or a URL included), without :data:`_FILLER` or words of two letters."""
    import re

    return [word for word in re.findall(r"[^\W_]+", (label or "").lower()) if word not in _FILLER and len(word) > 2]


def sync_slips(
    scene_id: str,
    words: Sequence[Any],
    windows: Sequence[StepWindow],
    *,
    cues: Sequence[PlacedCue] = (),
    tolerance: float = SYNC_TOLERANCE,
) -> list[SyncSlip]:
    """Where a narration names a step's element away from the moment it shows, beyond *tolerance* seconds.

    *words* are the narration's spoken words (``speech_timing.SpokenWord``: ``text``, ``start``), *windows* the
    scene's steps, both in seconds of the video. A cue tied to a step is judged against that step (*cues*): by its
    first word for ``align: start``, by the end of its last word for ``align: end``; every other step label of two
    letters or more is looked for in the words - its words said in a row - and judged by the first time it is said.
    Each step is judged once, the first slip it shows kept.

    One word never judges two steps both ways (#3533 H5): the words of a cue tied to a step belong to that step and
    are never looked for another step's label (except to clear it: a label said inside another step's tied cue
    within *tolerance* of its own step is on time, so that step has no slip), and words matching the labels of
    several steps belong to the step shown nearest the moment they are said (the later one on a tie), never to each of them.
    """
    slips: list[SyncSlip] = []
    judged: set[int] = set()
    by_step = {window.step: window for window in windows}
    for cue in cues:
        window = by_step.get(cue.step) if cue.step is not None else None
        if window is None:
            continue
        judged.add(window.step)
        if cue.align == "end":
            said_in = [word for word in words if cue.start - 0.05 <= word.start < cue.end]
            said = float(said_in[-1].end) if said_in else cue.end
        else:
            first = next((word for word in words if word.start >= cue.start - 0.05), None)
            said = first.start if first is not None else cue.start
        if abs(said - window.start) > tolerance:
            slips.append(SyncSlip(scene_id, _short(cue.text, 40), window.step, said, window.start))
    texts = [str(word.text).lower().strip("'\u2019") for word in words]
    tied = [
        (cue.start - 0.05, cue.end)
        for cue in cues
        if cue.step is not None and cue.step in by_step and cue.end > cue.start
    ]
    free = [not any(lo <= float(word.start) < hi for lo, hi in tied) for word in words]
    # Where each step's label is said: (position, words in the run), the first word of the run outside a tied cue.
    said_at: dict[int, list[tuple[int, int]]] = {}
    owners: dict[int, list[StepWindow]] = {}
    for window in windows:
        if window.step in judged:
            continue
        label = label_words(window.label)
        if not label:
            continue
        # Two of its words said in a row for a label of two or more, its one word otherwise.
        size = min(2, len(label))
        runs = {tuple(label[i : i + size]) for i in range(len(label) - size + 1)}
        # Said inside another step's tied cue within tolerance of this step: on time, no slip (#3533 H5 follow-up).
        if any(
            not all(free[at : at + size])
            and tuple(texts[at : at + size]) in runs
            and abs(float(words[at].start) - window.start) <= tolerance
            for at in range(len(texts) - size + 1)
        ):
            judged.add(window.step)
            continue
        hits = [
            (at, size)
            for at in range(len(texts) - size + 1)
            if all(free[at : at + size]) and tuple(texts[at : at + size]) in runs
        ]
        said_at[window.step] = hits
        for at, run in hits:
            for index in range(at, at + run):
                owners.setdefault(index, []).append(window)

    def _belongs(at: int, run: int, window: StepWindow) -> bool:
        # Every word of the run is the window's: a word two hits share (the same start or an overlap) goes to the
        # step shown nearest the moment it is said, so no word is judged against two steps. A tie goes to the later
        # step: the later start, then the higher step number when two steps start together.
        for index in range(at, at + run):
            said = float(words[index].start)
            nearest = min(owners.get(index) or [window], key=lambda w: (abs(said - w.start), -w.start, -w.step))
            if nearest.step != window.step:
                return False
        return True

    for window in windows:
        for at, size in said_at.get(window.step, ()):
            if not _belongs(at, size, window):
                continue
            said = float(words[at].start)
            if abs(said - window.start) > tolerance:
                slips.append(SyncSlip(scene_id, " ".join(texts[at : at + size]), window.step, said, window.start))
            judged.add(window.step)
            break
    return slips


def overrun_notes(scene_id: str, placed: Sequence[PlacedCue]) -> list[str]:
    """One sentence for each cue said late, naming its scene, its words, its step and the cue it collides with."""
    notes = []
    for cue in placed:
        if cue.overrun <= 0 or cue.collides_with is None:
            continue
        before = placed[cue.collides_with]
        where = f"step {cue.step}" if cue.step is not None else f"{cue.anchor:.2f} s"
        said = f"cue {before.index + 1}" + (f" (step {before.step})" if before.step is not None else "")
        notes.append(
            f'Scene {scene_id}: narration cue {cue.index + 1} ("{_short(cue.text)}") overruns by {cue.overrun:.1f} s: '
            f"it lands at {cue.start:.2f} s instead of {cue.start - cue.overrun:.2f} s ({where}), because {said} is "
            "still being said. Shorten that cue or tie this one to a later step."
        )
    return notes


def _short(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."
