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

"""A narration take kept to its own words when it is placed, and the gate on what is heard after them (#3088).

A speech model given the neighbouring narrations as context may start saying the next one before it stops: the take
ends with the first sound of the next sentence (a sibilant, ~150 ms at speech level), or with a breath or a hiss
after its last word. Placed whole, the scene ends on that sound, cut hard. So, at placement only (the cached take is
never changed):

* **Kept to its words** (:func:`kept_span`). The take is kept from its first word to its last, timed by the
  speech-to-text of its own voice check (``voice_check.SpokenSegment.heard_words``). Past each heard edge it keeps
  the speech energy contiguous with the word, voiced or in the high band (a final "s", "t" or "k" a speech-to-text
  end often comes before, :func:`speech_frames`), until it falls away (at most :data:`WORD_CEILING_SECONDS`, a
  ceiling only, #3149), and stops at the first gap of
  :data:`GAP_SECONDS` without it; anything after the gap (a leaked onset, which comes after a pause) is dropped, and
  so is a breath or a hiss too quiet to be speech. A take whose words are not known, or whose first or last heard
  word is not its text's, is kept from its first voiced frame instead (the voiced frames: energy under 2.5 kHz,
  :func:`voiced_frames`), never inside a heard word; past its last voiced frame it keeps the same speech energy as
  past a heard last word, across the same closure (#3205: a final "s", "t" or "k" is unvoiced, and a take whose
  words are not known would lose it).
* **Faded** (:func:`shape`): equal-power, in over :data:`FADE_IN_SECONDS`, out over :data:`FADE_OUT_SECONDS`, each
  outside the word's kept release, never inside it.
* **Gated** (:func:`tail_bursts`): on the stem as placed, a burst of the high band (2.5-10 kHz) at least
  :data:`BURST_SECONDS` long, :data:`BURST_DB` over the floor, with no voiced energy under it, heard after a
  narration's last word (past its release), is a finding that refuses the render like a failed narration.
* **Reported** (:class:`Trim`, #3106): what was kept of each take (its head and tail times, the ms dropped at each
  end), the gate's result (a burst found or not, the loudest high band it heard over the bed, or why it heard
  nothing) and whether the kept span ends inside the last word. Where the last word ends is measured on the audio
  (:func:`audible_word_end`: its voiced or high-band energy over the bed, contiguous with it), never on the
  speech-to-text end alone, which a final "s", "t" or "k" outlasts; the quality report states it per narration.
  A kept span that still cuts into the sounding word by :data:`CUT_BLOCK_MS` or more is a blocking finding of the
  render (#3149), its cut measured, or stated as a lower bound when the measure reaches
  :data:`AUDIBLE_REACH_SECONDS`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

#: Analysis frames, in seconds.
FRAME_SECONDS = 0.010
#: The most of a word's decaying voiced energy kept past its end (and before its start).
RELEASE_SECONDS = 0.120
#: How far before a heard word's start its speech energy is followed at most (a first word that starts unvoiced).
WORD_REACH_SECONDS = 0.250
#: How far past the last heard word's end its sound is followed at most (#3149): only a hard ceiling, well beyond
#: any final consonant, since a speech-to-text end can be early by 300 ms and more; the tail itself stops where the
#: word's sound falls to the bed (:func:`kept_span`), never at a fixed reach.
WORD_CEILING_SECONDS = 0.600
#: The silence that ends a word's release: this many seconds without speech energy (a leaked onset follows a pause).
GAP_SECONDS = 0.030
#: Past the last word (#3205): a closure inside it (before a final "s", "t" or "k", longer on a slowed take) is
#: bridged when the word's speech energy comes back within this long, if nothing in it is silent for
#: :data:`SILENT_CLOSURE_SECONDS` (silent: no voiced energy, no high band over the bed, :func:`audible_frames`). A
#: leaked onset of the next sentence comes after a longer pause, and is dropped.
CLOSURE_SECONDS = 0.060
SILENT_CLOSURE_SECONDS = 0.040
#: A frame of the high band within this of the take's speech level (dB) is speech (a sibilant, a plosive burst);
#: a breath or a hiss is quieter.
UNVOICED_RANGE_DB = 18.0
#: Equal-power fades at the kept edges.
FADE_IN_SECONDS = 0.008
FADE_OUT_SECONDS = 0.030
#: The least kept before the first word: the fade in never eats the word's onset.
HEAD_LEAD_SECONDS = 0.040
#: The bands: voiced energy under the split, sibilants and hiss over it.
VOICED_BAND = (150.0, 2500.0)
HIGH_BAND = (2500.0, 10000.0)
#: A frame is voiced when its low band is within this of the take's speech level (dB) and over its high band.
VOICED_RANGE_DB = 30.0
#: The gate: a high-band run this long at least, this far over the floor (dB), its high band this far over its low.
BURST_SECONDS = 0.060
BURST_DB = 10.0
UNVOICED_MARGIN_DB = 3.0
#: The floor the gate measures against is never lower than this (dBFS): digital silence is no bed.
FLOOR_DBFS = -70.0
#: How far after a narration's last word the gate listens, at most.
LISTEN_SECONDS = 1.0
#: How far past a last word's end (as heard, or its last voiced frame) its sound is followed on the audio to find
#: where it really ends (:func:`audible_word_end`): a final sibilant or plosive release outlasts a speech-to-text end.
#: Past the kept ceiling and its fade, so a cut the ceiling causes is measured; reached, the cut is a lower bound.
AUDIBLE_REACH_SECONDS = 1.0
#: A frame still sounds the word when it is voiced or its high band is this far over the bed (dB) and within
#: :data:`AUDIBLE_RANGE_DB` of the take's speech level (a faint hiss or breath is no word).
AUDIBLE_DB = BURST_DB
AUDIBLE_RANGE_DB = 36.0
#: A kept span that stops this many ms or more before its last word stops sounding cuts it: a blocking finding of
#: the render (#3149), never a facts line; under it is the fade out's own decay and a 10 ms frame.
CUT_BLOCK_MS = 40

Timed = tuple[str, float, float]


@dataclass(frozen=True)
class Levels:
    """The low and high band levels of each :data:`FRAME_SECONDS` frame of a signal, in dBFS."""

    low: np.ndarray
    high: np.ndarray
    rate: int

    @property
    def frame(self) -> int:
        return max(1, round(FRAME_SECONDS * self.rate))

    def __len__(self) -> int:
        return len(self.low)


def band_levels(samples: np.ndarray, rate: int) -> Levels:
    """The :data:`VOICED_BAND` and :data:`HIGH_BAND` levels of *samples* (mono), frame by frame."""
    hop = max(1, round(FRAME_SECONDS * rate))
    count = len(samples) // hop
    if count == 0:
        empty = np.zeros(0, dtype=np.float64)
        return Levels(empty, empty, rate)
    frames = np.asarray(samples[: count * hop], dtype=np.float64).reshape(count, hop)
    power = np.abs(np.fft.rfft(frames * np.hanning(hop), axis=1)) ** 2
    freqs = np.fft.rfftfreq(hop, 1.0 / rate)
    scale = 2.0 / (hop * np.sum(np.hanning(hop) ** 2))

    def level(band: tuple[float, float]) -> np.ndarray:
        inside = (freqs >= band[0]) & (freqs < min(band[1], rate / 2))
        return np.asarray(10.0 * np.log10(power[:, inside].sum(axis=1) * scale + 1e-12), dtype=np.float64)

    return Levels(level(VOICED_BAND), level(HIGH_BAND), rate)


def voiced_frames(levels: Levels) -> np.ndarray:
    """Which frames carry voiced speech: the low band near the take's speech level, and over the high band."""
    if not len(levels):
        return np.zeros(0, dtype=bool)
    speech = float(np.percentile(levels.low, 95))
    return (levels.low >= speech - VOICED_RANGE_DB) & (levels.low >= levels.high)


def speech_frames(levels: Levels) -> np.ndarray:
    """Which frames carry speech energy: voiced (:func:`voiced_frames`), or a high band within
    :data:`UNVOICED_RANGE_DB` of the take's speech level (a sibilant, a plosive release)."""
    if not len(levels):
        return np.zeros(0, dtype=bool)
    speech = float(np.percentile(levels.low, 95))
    return voiced_frames(levels) | (levels.high >= speech - UNVOICED_RANGE_DB)


def audible_frames(samples: np.ndarray, rate: int, levels: Levels) -> np.ndarray:
    """Which frames still sound a word to :func:`audible_word_end`: voiced, or a high band :data:`AUDIBLE_DB` over
    the bed (:func:`_floor`) and within :data:`AUDIBLE_RANGE_DB` of the take's speech level."""
    if not len(levels):
        return np.zeros(0, dtype=bool)
    speech = float(np.percentile(levels.low, 95))
    least = max(_floor(samples, rate, None) + AUDIBLE_DB, speech - AUDIBLE_RANGE_DB)
    return voiced_frames(levels) | (levels.high >= least)


def _tail(sounding: np.ndarray, audible: np.ndarray, frame: int, reach: int, closure: int, silent: int) -> int:
    """How many frames from *frame* onwards carry the last word's speech energy (*sounding*), at most *reach*: a
    run without it is bridged when it is shorter than *closure* frames and holds fewer than *silent* frames that do
    not sound at all (*audible*: the measure's own test, :func:`audible_word_end`), so the keep never stops where
    the measure goes on (#3205); a longer pause ends the word."""
    kept = run = quiet = 0
    count = 0
    while count < reach:
        index = frame + count
        if not 0 <= index < len(sounding):
            break
        count += 1
        if sounding[index]:
            kept, run, quiet = count, 0, 0
            continue
        run += 1
        if not audible[index]:
            quiet += 1
        if run >= closure or quiet >= silent:
            break
    return kept


def _contiguous(sounding: np.ndarray, frame: int, step: int, reach: int, gap: int) -> int:
    """How many frames from *frame* (going by *step*, +1 or -1) carry speech energy contiguous with it, at most
    *reach*: up to the last sounding frame before the first run of *gap* frames without it, or the take's edge."""
    kept = quiet = 0
    count = 0
    while count < reach:
        index = frame + step * count
        if not 0 <= index < len(sounding):
            break
        count += 1
        if sounding[index]:
            kept, quiet = count, 0
        else:
            quiet += 1
            if quiet >= gap:
                break
    return kept


def _tokens(text: str | None) -> list[str]:
    from app.services.video_studio.voice_check import normalized_tokens

    return normalized_tokens(text or "")


def _heard(words: Sequence[Timed] | None) -> list[Timed]:
    """The words heard as the voice check keeps them (raw ``(text, start, end)``), normalised as the text is
    (``voice_check.timed_tokens``), each with its time."""
    from types import SimpleNamespace

    from app.services.video_studio.voice_check import timed_tokens

    timed = [SimpleNamespace(text=str(w[0]), start=float(w[1]), end=float(w[2])) for w in (words or ()) if w]
    return [w for w in timed_tokens([w for w in timed if w.end >= w.start >= 0.0]) if w[0]]


def kept_span(
    samples: np.ndarray, rate: int, words: Sequence[Timed] | None = None, text: str | None = None
) -> tuple[int, int]:
    """The samples of a take (mono at *rate*) kept when it is placed: ``(first, end)``, end past the last.

    From its first word less its lead to its last word plus its release (the speech energy contiguous with the word,
    up to a :data:`GAP_SECONDS` gap, at most :data:`WORD_CEILING_SECONDS` after the last word and
    :data:`WORD_REACH_SECONDS` before the first) and the fade past it, by the heard
    *words* (``(token, start, end)`` in the take's seconds); by its voiced frames where a heard edge word is not
    *text*'s or no word is known, the tail then followed past the last voiced frame by the same speech energy and
    closure rule (#3205). Never inside a heard word; the whole take when nothing in it is voiced.
    """
    total = len(samples)
    levels = band_levels(samples, rate)
    voiced = voiced_frames(levels)
    sounding = speech_frames(levels)
    hop = levels.frame
    if not voiced.any():
        return 0, total
    first_voiced, last_voiced = int(np.argmax(voiced)), len(voiced) - 1 - int(np.argmax(voiced[::-1]))
    heard = _heard(words)
    written = _tokens(text)
    voiced_start, voiced_end = first_voiced * hop / rate, (last_voiced + 1) * hop / rate
    # An edge timed by a heard word of the text follows its speech energy, voiced or not; a first edge read off the
    # voiced frames (no word known, or not the text's) follows voiced energy only. The tail always follows the speech
    # energy (#3205): a last word whose time is not known ends on an unvoiced "s", "t" or "k" all the same, and the
    # closure rule below still drops a leaked onset after a pause.
    head_sound = voiced
    tail_sound = sounding
    if heard:
        start, end = float(heard[0][1]), float(heard[-1][2])
        if not written or heard[0][0] != written[0]:
            start = min(start, voiced_start)
        else:
            head_sound = sounding
        if not written or heard[-1][0] != written[-1]:
            end = max(end, voiced_end)
    else:
        start, end = voiced_start, voiced_end
    # Past the last word as heard: the speech energy contiguous with it, voiced or a final sibilant or plosive (a
    # speech-to-text end is often early, by 300 ms and more: #3149), until it falls away, across a closure inside
    # the word (#3205: CLOSURE_SECONDS at most, never SILENT_CLOSURE_SECONDS of silence; a leaked onset comes after
    # a longer pause), WORD_CEILING_SECONDS at most; then the fade out, after that release and never inside it.
    reach = round(WORD_REACH_SECONDS * rate / hop)
    ceiling = round(WORD_CEILING_SECONDS * rate / hop)
    gap = max(1, round(GAP_SECONDS * rate / hop))
    closure = max(1, round(CLOSURE_SECONDS * rate / hop))
    silent = max(1, round(SILENT_CLOSURE_SECONDS * rate / hop))
    tail_frame = min(len(tail_sound), int(np.ceil(end * rate / hop)))
    extra = _tail(tail_sound, audible_frames(samples, rate, levels), tail_frame, ceiling, closure, silent)
    stop = max(end * rate, (tail_frame + extra) * hop if extra else 0) + FADE_OUT_SECONDS * rate
    # Before the first word, the same rule (a first word that starts unvoiced), then the fade in before it.
    head_frame = int(np.floor(start * rate / hop))
    lead = _contiguous(head_sound, head_frame - 1, -1, reach, gap)
    onset = min(start * rate, (head_frame - lead) * hop) if lead else start * rate
    begin = min(onset - FADE_IN_SECONDS * rate, start * rate - HEAD_LEAD_SECONDS * rate)
    first = max(0, int(np.floor(begin)))
    last = min(total, int(np.ceil(stop)))
    return (first, last) if last > first else (0, total)


def shape(samples: np.ndarray, rate: int, kept: tuple[int, int] | None = None) -> np.ndarray:
    """*samples* silent outside *kept* (``(first, end)``, the whole take by default) and faded at its edges:
    equal-power, in over :data:`FADE_IN_SECONDS`, out over :data:`FADE_OUT_SECONDS`, each at most half of it."""
    out = np.asarray(samples, dtype=np.float32).copy()
    first, end = kept if kept is not None else (0, len(out))
    first, end = max(0, first), min(len(out), end)
    out[:first] = 0.0
    out[end:] = 0.0
    length = end - first
    if length <= 0:
        return out
    n_in = min(round(FADE_IN_SECONDS * rate), length // 2)
    n_out = min(round(FADE_OUT_SECONDS * rate), length // 2)
    if n_in > 0:
        out[first : first + n_in] *= np.sin(0.5 * np.pi * (np.arange(n_in) + 0.5) / n_in).astype(np.float32)
    if n_out > 0:
        out[end - n_out : end] *= np.cos(0.5 * np.pi * (np.arange(n_out) + 0.5) / n_out).astype(np.float32)
    return out


@dataclass(frozen=True)
class Burst:
    """A high-band burst heard after a narration's last word: from, to (seconds of the signal), and its level over
    the floor (dB)."""

    start: float
    end: float
    over_db: float

    @property
    def milliseconds(self) -> int:
        return round((self.end - self.start) * 1000)


def last_word_end(
    samples: np.ndarray, rate: int, words: Sequence[Timed] | None = None, text: str | None = None
) -> float:
    """Where a take's last word ends, in its seconds: the last heard word when it is *text*'s last, else the later of
    it and the take's last voiced frame."""
    levels = band_levels(samples, rate)
    voiced = voiced_frames(levels)
    voiced_end = (len(voiced) - int(np.argmax(voiced[::-1]))) * levels.frame / rate if voiced.any() else 0.0
    heard = _heard(words)
    if not heard:
        return voiced_end
    written = _tokens(text)
    end = float(heard[-1][2])
    return end if written and heard[-1][0] == written[-1] else max(end, voiced_end)


def audible_word_end(samples: np.ndarray, rate: int, word_end: float) -> float:
    """Where a take's last word stops sounding on the audio, in its seconds (#3106): from *word_end*
    (:func:`last_word_end`), the frames contiguous with it that are voiced or whose high band is :data:`AUDIBLE_DB`
    over the bed (:func:`_floor`) and within :data:`AUDIBLE_RANGE_DB` of the take's speech level (a final "s", "t"
    or "k" quieter than the speech the placement follows), at most :data:`AUDIBLE_REACH_SECONDS`, up to the first
    :data:`GAP_SECONDS` without them; never before *word_end*."""
    levels = band_levels(samples, rate)
    if not len(levels):
        return word_end
    hop = levels.frame
    sounding = audible_frames(samples, rate, levels)
    frame = min(len(sounding), max(0, int(np.floor(word_end * rate / hop))))
    reach = round(AUDIBLE_REACH_SECONDS * rate / hop)
    gap = max(1, round(GAP_SECONDS * rate / hop))
    extra = _contiguous(sounding, frame, 1, reach, gap)
    return max(word_end, (frame + extra) * hop / rate) if extra else word_end


def audible_end_capped(word_end: float, audible_end: float | None) -> bool:
    """Whether :func:`audible_word_end` stopped at its reach (:data:`AUDIBLE_REACH_SECONDS`) while the word still
    sounded: the end it gives, and a cut measured from it, is then a lower bound."""
    if audible_end is None:
        return False
    return audible_end - word_end >= AUDIBLE_REACH_SECONDS - FRAME_SECONDS / 2


def _floor(samples: np.ndarray, rate: int, speech: np.ndarray | None) -> float:
    """The bed the gate measures against: the quietest tenth of the high band of *speech* (*samples* by default),
    never under :data:`FLOOR_DBFS`."""
    reference = band_levels(samples if speech is None else speech, rate)
    return max(FLOOR_DBFS, float(np.percentile(reference.high, 10)) if len(reference) else FLOOR_DBFS)


def gate_peak_db(
    samples: np.ndarray, rate: int, *, after: float, until: float, speech: np.ndarray | None = None
) -> float | None:
    """The loudest high band of *samples* between *after* and *until* (seconds), in dB over the gate's bed
    (:func:`tail_bursts`); ``None`` when that window holds no whole frame."""
    floor = _floor(samples, rate, speech)
    lo, hi = max(0, round(after * rate)), min(len(samples), round(until * rate))
    levels = band_levels(samples[lo:hi], rate) if hi > lo else None
    if levels is None or not len(levels):
        return None
    return round(float(np.max(levels.high)) - floor, 1)


@dataclass(frozen=True)
class Trim:
    """What placing a take kept of it and what the gate heard after its last word (#3106), in seconds of the take.

    *kept_from* and *kept_to* bound the span kept (:func:`kept_span`) of a take *length* long; *word_end* is where
    its last word ends (:func:`last_word_end`), *heard_end* where its last heard word ends (``None``: no word
    heard), *audible_end* where it stops sounding on the audio (:func:`audible_word_end`; ``None``: not measured);
    the gate listened from *gate_from* to *gate_to* and found *bursts*, the loudest high band there *peak_db* over
    the bed (``None``: nothing to listen to).
    """

    kept_from: float
    kept_to: float
    length: float
    word_end: float
    heard_end: float | None
    gate_from: float
    gate_to: float
    bursts: tuple[Burst, ...] = ()
    peak_db: float | None = None
    audible_end: float | None = None

    @property
    def head_dropped_ms(self) -> int:
        return max(0, round(self.kept_from * 1000))

    @property
    def tail_dropped_ms(self) -> int:
        return max(0, round((self.length - self.kept_to) * 1000))

    @property
    def cut_into_word_ms(self) -> int:
        """How far before the end of the last word the kept span stops (ms): the later of its heard end and where it
        stops sounding on the audio; 0 when it keeps it whole."""
        ends = [end for end in (self.heard_end, self.audible_end) if end is not None]
        if not ends:
            return 0
        # Never past the take's own end: a word heard (or timed) after it is not in the take, so no trim cuts it
        # (#3149: a blocking finding must never fire on a speech-to-text time the audio does not hold).
        return max(0, round((min(max(ends), self.length) - self.kept_to) * 1000))

    @property
    def cut_is_lower_bound(self) -> bool:
        """Whether the word was still sounding where its measure stopped (:func:`audible_end_capped`): the cut is then
        at least :attr:`cut_into_word_ms`."""
        return self.cut_into_word_ms > 0 and audible_end_capped(self.word_end, self.audible_end)

    @property
    def cuts_word(self) -> bool:
        """Whether the kept span cuts into the sounding last word: a blocking finding (#3149)."""
        return self.cut_into_word_ms >= CUT_BLOCK_MS

    def as_dict(self) -> dict:
        loudest = max(self.bursts, key=lambda b: b.over_db) if self.bursts else None
        return {
            "kept": {"from": round(self.kept_from, 3), "to": round(self.kept_to, 3)},
            "take_seconds": round(self.length, 3),
            "dropped_ms": {"head": self.head_dropped_ms, "tail": self.tail_dropped_ms},
            "last_word_end": round(self.word_end, 3),
            "last_heard_word_end": round(self.heard_end, 3) if self.heard_end is not None else None,
            "last_word_audible_end": round(self.audible_end, 3) if self.audible_end is not None else None,
            "gate": {
                "from": round(self.gate_from, 3),
                "to": round(self.gate_to, 3),
                "listened_ms": max(0, round((self.gate_to - self.gate_from) * 1000)),
                "burst": bool(self.bursts),
                "bursts": len(self.bursts),
                "burst_ms": loudest.milliseconds if loudest else None,
                "over_db": loudest.over_db if loudest else self.peak_db,
            },
            "cut_into_word_ms": self.cut_into_word_ms,
            "cut_is_lower_bound": self.cut_is_lower_bound,
        }


def trim_of(
    samples: np.ndarray,
    rate: int,
    kept: tuple[int, int],
    *,
    words: Sequence[Timed] | None,
    word_end: float,
    after: float,
    until: float,
    bursts: Sequence[Burst],
    placed: np.ndarray,
) -> Trim:
    """The :class:`Trim` of a take (*samples* at *rate*) placed as *placed* with *kept* (``(first, end)``), its last
    word ending at *word_end* (:func:`last_word_end`), its gate having listened from *after* to *until* and found
    *bursts* (all in seconds of the take)."""
    heard = _heard(words)
    return Trim(
        kept_from=kept[0] / rate,
        kept_to=kept[1] / rate,
        length=len(samples) / rate,
        word_end=word_end,
        heard_end=float(heard[-1][2]) if heard else None,
        # #3149: a take that ends before the gate's start has an empty window, printed from its start to its start,
        # never "from 6.34 to 6.339".
        gate_from=after,
        gate_to=max(after, until),
        bursts=tuple(bursts),
        peak_db=gate_peak_db(placed, rate, after=after, until=until, speech=samples),
        audible_end=audible_word_end(samples, rate, word_end),
    )


def tail_bursts(
    samples: np.ndarray, rate: int, *, after: float, until: float, speech: np.ndarray | None = None
) -> list[Burst]:
    """The high-band bursts of *samples* between *after* and *until* (seconds): at least :data:`BURST_SECONDS` of
    frames whose high band is :data:`BURST_DB` over the floor and over their low band by
    :data:`UNVOICED_MARGIN_DB` (no voiced energy under it). The floor is the quietest tenth of the high band over
    *speech* (the narration's own samples; *samples* by default), never under :data:`FLOOR_DBFS`."""
    floor = _floor(samples, rate, speech)
    lo, hi = max(0, round(after * rate)), min(len(samples), round(until * rate))
    if hi <= lo:
        return []
    levels = band_levels(samples[lo:hi], rate)
    hot = (levels.high >= floor + BURST_DB) & (levels.high >= levels.low + UNVOICED_MARGIN_DB)
    found: list[Burst] = []
    least = round(BURST_SECONDS / FRAME_SECONDS)
    index = 0
    while index < len(hot):
        if not hot[index]:
            index += 1
            continue
        stop = index
        while stop < len(hot) and hot[stop]:
            stop += 1
        if stop - index >= least:
            over = float(np.max(levels.high[index:stop])) - floor
            found.append(Burst(after + index * FRAME_SECONDS, after + stop * FRAME_SECONDS, round(over, 1)))
        index = stop
    return found
