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

"""A frame at a cut drawn as the two scenes at once: the picture gate of every cut join (point 2 of issue #8721).

A cut joins two scenes with no frame of both: the scene before to its last frame, the scene coming in from its first
(``frame_owners``). A frame that is a mix of the two - a fraction of a frame at the join, a shutter of motion blur
reaching across it - is a double exposure the audience sees at once, yet no gate read it: ``double_images`` reads
recording scenes alone and never across a cut, and the frozen-picture watch decodes at most 30 frames a second, so
one frame of a 60 fps render is not even read.

This gate reads the encoded MP4 itself, at the render's own frame rate, on the frames around each cut join only -
``join - 2`` to ``join + 1``, ``join`` the first frame of the scene coming in - and judges the last frame before the
cut and the first after it, each against its two neighbours (``double_frames.read_blend``): a frame that reads as a
mix of them is a ``double_image`` finding with its frame, its second and the scene pair. A render and a scene preview
(``render_video_scene``) run it alike on the joins their MP4 plays; a crossfade, a fade or any transition that lasts is
never read here.

A clean pass is said as well as a finding (issue #8935): :func:`read_cuts` answers a :class:`CutCheck`, the joins it read
beside its findings, stored on the render's checks as ``checks.cuts`` and said in one ``Cuts:`` line of its facts, so a
render whose cuts are clean is told from one whose gate never ran.

A stored render judged again reads its joins where its MP4 cuts, never where the plan saved since puts them (issue
#3137): :func:`mp4_timeline` finds each planned cut on the MP4's own frames, at its own frame rate, and moves the plan
onto the MP4's timeline (:func:`retimed`), so the joins, the crossfades and the scene of each finding are the MP4's.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

import numpy as np
from app.services.video_studio.double_frames import read_blend
from app.services.video_studio.frame_owners import FrameOwners, cut_times
from app.services.video_studio.render_checks import (DOUBLE_IMAGE, FINDINGS,
                                                     PASSED, SKIPPED, WARN,
                                                     Finding, clock)

#: The frames read around a cut: from two before its first frame to one after it.
BEFORE, AFTER = 2, 1
#: The mix of the two neighbours a frame at a cut must be to be a double exposure: under the first or past the last,
#: one picture reads alone (an encoder's ringing on the frame after a cut reads about 0.05).
BLEND_RANGE = (0.2, 0.8)
#: The share of the neighbours' difference a mix may leave unexplained (``double_frames.MAX_RESIDUAL``).
MAX_RESIDUAL = 0.25
#: The seconds searched each side of a planned cut, beyond the plan's drift from the MP4, for the cut the MP4 plays.
SEARCH_SLACK = 0.25
#: How many times the window's usual frame-to-frame change the largest one must be to be read as the cut.
CUT_PEAK_RATIO = 3.0
#: The mean grey change (0 to 255) under which no frame-to-frame change is read as a cut.
CUT_PEAK_FLOOR = 6.0
#: A cut between two scenes of one take, the page alone changing (a list swapped for another under the same chrome),
#: changes the thumbnail by 4 or so, under :data:`CUT_PEAK_FLOOR`: a change of at least this many grey levels is read
#: as the cut all the same when it is :data:`CUT_PEAK_DOMINANCE` times every other change of the window, the frames
#: next to it left out (issue #3137: 4.3 at the cut, a caption fading in 0.1 a frame).
CUT_PEAK_LOW_FLOOR = 2.5
CUT_PEAK_DOMINANCE = 5.0
#: The size frames are decoded at to find a cut: a cut changes the whole picture, a thumbnail shows it.
CUT_SEARCH_SIZE = (96, 54)
#: What to change for a blended frame at a cut.
REMEDY = (
    "the frame at a cut mixes the two scenes: render again on this build, and report the render with this frame if a "
    "cut still draws one (the cut is placed on a whole frame and no shutter crosses it)"
)


@dataclass(frozen=True)
class Join:
    """A cut join on the encoded frames: the first frame of the scene coming in, its index, and the scene pair."""

    frame: int
    index: int
    before: str
    after: str


def all_cut_joins(owners: FrameOwners) -> list[Join]:
    """Every cut join of *owners*, wherever it lies: a join no transition that lasts covers."""
    out = []
    for index in range(1, len(owners.spans)):
        if owners.blended[index]:
            continue
        frame = owners.spans[index][0]
        if owners.spans[index - 1][1] <= frame:
            out.append(Join(frame, index, owners.ids[index - 1], owners.ids[index]))
    return out


def cut_joins(owners: FrameOwners, *, first: int = 0, end: int | None = None) -> list[Join]:
    """The cut joins of *owners* whose frames ``join - BEFORE`` to ``join + AFTER`` all lie in ``[first, end)``."""
    stop = owners.total if end is None else min(end, owners.total)
    return [join for join in all_cut_joins(owners) if join.frame - BEFORE >= first and join.frame + AFTER < stop]


@dataclass
class CutCheck:
    """What the cut gate read of an MP4 (:func:`read_cuts`): the joins it read, those it left and why, its findings."""

    fps: float
    joins: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    def as_summary(self, *, read_on: str = "final MP4") -> dict:
        """``checks.cuts``: ``{status, fps, joins_read, joins: [{frame, seconds, scenes}], skipped, findings,
        read_on}``; *status* ``passed`` with every join clean or none to read, ``findings`` with a double image."""
        return {
            "status": FINDINGS if self.findings else PASSED,
            "fps": round(self.fps, 3),
            "joins_read": len(self.joins),
            "joins": self.joins[:40],
            "skipped": self.skipped[:40],
            "findings": len(self.findings),
            "read_on": read_on,
        }


def not_read(reason: str) -> dict:
    """``checks.cuts`` of a gate that could not run: *reason* said in its ``Cuts:`` line."""
    return {"status": SKIPPED, "reason": reason}


def _fps_said(fps: Any) -> str:
    return f"{fps:g}" if isinstance(fps, int | float) else str(fps)


def summary_line(cuts: dict) -> str | None:
    """The ``Cuts:`` fact of a render's answer (``render_checks.check_lines``); ``None`` with no cut check stored."""
    status = cuts.get("status")
    if not status:
        return None
    if status == SKIPPED:
        return f"Cuts: not read ({cuts.get('reason') or 'no reason recorded'})."
    read, skipped = int(cuts.get("joins_read") or 0), [s for s in cuts.get("skipped") or [] if isinstance(s, dict)]
    where = f" on the {cuts['read_on']}" if cuts.get("read_on") else ""
    if not read and not skipped:
        return f"Cuts: no cut join{where}."
    line = f"Cuts: {read} join{'s' if read != 1 else ''} read at {_fps_said(cuts.get('fps'))} fps{where}"
    found = int(cuts.get("findings") or 0)
    if read:
        line += (
            f", {found} frame{'s' if found != 1 else ''} of two scenes (listed below)"
            if found
            else ", no frame of two scenes"
        )
    if skipped:
        why = sorted({str(s.get("why") or "") for s in skipped} - {""})
        line += f"; {len(skipped)} not read" + (f" ({'; '.join(why)})" if why else "")
    return line + "."


def mixed(before: Any, frame: Any, after: Any) -> float | None:
    """How much of *after* the *frame* is a mix of *before* and *after* (grey arrays), ``None`` when it is no mix:
    one picture alone, or a picture of its own the two do not explain."""
    read = read_blend(before, frame, after)
    if read is None:
        return None
    low, high = BLEND_RANGE
    return read.blend if low < read.blend < high and read.residual < MAX_RESIDUAL else None


def judge(join: Join, frames: list[Any], fps: float, *, offset: float = 0.0) -> Finding | None:
    """The finding of *join* read on its *frames* (``join - BEFORE`` to ``join + AFTER``, grey), ``None`` when its
    frames are clean; *offset*: the second of the document the MP4 starts at (a scene preview's)."""
    if len(frames) < BEFORE + AFTER + 1:
        return None
    # The last frame before the cut, between the one before it and the first after; the first after, between the last
    # before and the one after it.
    reads = [
        (join.frame - 1, mixed(frames[0], frames[1], frames[2])),
        (join.frame, mixed(frames[1], frames[2], frames[3])),
    ]
    hits = [(frame, blend) for frame, blend in reads if blend is not None]
    if not hits:
        return None
    frame, blend = max(hits, key=lambda hit: min(hit[1], 1 - hit[1]))
    at = max(0.0, frame / fps - offset)
    start, end = at, at + 1 / fps
    return Finding(
        DOUBLE_IMAGE,
        round(start, 3),
        round(end, 3),
        join.after if frame >= join.frame else join.before,
        f"the frame at the cut from {join.before} to {join.after} draws two pictures at once "
        f"({clock(start)} to {clock(end)}), frame {frame} at {clock(at)} a {round(100 * blend)}% mix of the two "
        f"scenes: {REMEDY}",
        WARN,
        {
            "frames": 1,
            "frame": frame,
            "frame_at": round(at, 3),
            "blend": round(blend, 3),
            "join": "cut",
            "scenes": [join.before, join.after],
        },
        code="double_image",
        params={"frames": 1, "start": clock(start), "end": clock(end)},
    )


def cut_frame(changes: list[float], first: int) -> int | None:
    """The frame a cut brings its scene in on, read on *changes* (the mean grey change from each decoded frame to the
    next, the first frame decoded being frame *first*): the frame after the largest change, when that change stands
    out of the window (:data:`CUT_PEAK_RATIO` times its median, at least :data:`CUT_PEAK_FLOOR`, or a low-contrast
    cut: at least :data:`CUT_PEAK_LOW_FLOOR` and :data:`CUT_PEAK_DOMINANCE` times every other change); else ``None``."""
    if len(changes) < 3:
        return None
    peak = max(range(len(changes)), key=changes.__getitem__)
    usual = float(np.median(changes))
    if changes[peak] < CUT_PEAK_RATIO * usual:
        return None
    if changes[peak] >= CUT_PEAK_FLOOR:
        return first + peak + 1
    # A relative peak: the one change of the window, every other (its two neighbours aside) far under it.
    others = [change for index, change in enumerate(changes) if abs(index - peak) > 1]
    if changes[peak] >= CUT_PEAK_LOW_FLOOR and changes[peak] >= CUT_PEAK_DOMINANCE * max(others, default=0.0):
        return first + peak + 1
    return None


def retimed(
    document: dict[str, Any], anchors: list[tuple[float, float]], *, fps: float, seconds: float
) -> dict[str, Any]:
    """*document* moved onto an MP4 of *seconds* at *fps*: every scene's start and end carried through *anchors*
    (``(planned second, second on the MP4)``, the video's start and end added), linearly between two of them, so a
    planned cut found on the MP4 lies exactly on the frame the MP4 cuts at; a transition's declared length is kept."""
    planned_end = float(document.get("duration") or 0.0) or max(
        (float(s.get("end") or 0.0) for s in document.get("scenes") or [] if isinstance(s, dict)), default=0.0
    )
    points = [(0.0, 0.0), *sorted(anchors), (planned_end, seconds)]
    kept: list[tuple[float, float]] = []
    for planned, measured in points:
        # A pair that would run the timeline backwards (or stand still) is left out: the map stays increasing.
        if not kept or (planned > kept[-1][0] and measured > kept[-1][1]):
            kept.append((planned, measured))

    def on_mp4(at: float) -> float:
        for (x0, y0), (x1, y1) in pairwise(kept):
            if at <= x1:
                return y0 if at <= x0 else (y1 if at >= x1 else y0 + (at - x0) * (y1 - y0) / (x1 - x0))
        return kept[-1][1] + (at - kept[-1][0])

    scenes = [
        {**scene, "start": on_mp4(float(scene.get("start") or 0.0)), "end": on_mp4(float(scene.get("end") or 0.0))}
        if isinstance(scene, dict)
        else scene
        for scene in document.get("scenes") or []
    ]
    return {**document, "scenes": scenes, "fps": fps, "duration": seconds, "frames": max(1, round(seconds * fps))}


@dataclass
class Timeline:
    """A plan read on the MP4 it was rendered to (:func:`mp4_timeline`): the plan moved onto the MP4, and each planned
    cut with the second the MP4 cuts at (``None`` where no cut stood out near it)."""

    document: dict[str, Any]
    cuts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def found(self) -> list[dict[str, Any]]:
        return [cut for cut in self.cuts if cut["measured"] is not None]

    @property
    def placed(self) -> set[str]:
        """The scenes coming in by a cut the MP4 was not read to cut at: their joins lie where the plan puts them,
        between the cuts read, and are never judged as cuts (:func:`read_cuts` ``placed``)."""
        return {str(cut["scene"]) for cut in self.cuts if cut["measured"] is None and cut.get("scene")}

    def note(self, planned_seconds: float, seconds: float) -> str:
        """What the re-judge says of the timeline it read its frames on."""
        found = self.found
        head = f"The revision plans {planned_seconds:.1f} s and the MP4 plays {seconds:.1f} s"
        if not self.cuts:
            return f"{head}: no cut to read, scene times stretched onto the MP4."
        moved = max((abs(cut["measured"] - cut["planned"]) for cut in found), default=0.0)
        line = (
            f"{head}: {len(found)} of {len(self.cuts)} cut(s) read on the MP4's frames at "
            f"{float(self.document['fps']):g} fps and the scene times moved onto them (largest move {moved:.2f} s)"
        )
        if missed := len(self.cuts) - len(found):
            line += f"; {missed} placed between the cuts read, no change standing out near them"
        return line + "."


async def mp4_timeline(final_path: str, document: dict[str, Any], *, fps: float, seconds: float) -> Timeline:
    """*document* read on the MP4 at *final_path* (*seconds* long, *fps* frames a second): each planned cut searched
    on the MP4's frames within the plan's drift from the MP4 (plus :data:`SEARCH_SLACK`), never before the cut read
    before it, and the plan moved onto the cuts found (:func:`retimed`) - the joins, the crossfades and the scene of
    each second are then the MP4's, never the plan saved since (issue #3137)."""
    from app.services.video_studio import encoder

    planned_end = float(document.get("duration") or 0.0) or seconds
    reach = abs(seconds - planned_end) + SEARCH_SLACK
    width, height = CUT_SEARCH_SIZE
    cuts: list[dict[str, Any]] = []
    anchors: list[tuple[float, float]] = []
    floor = 0
    scenes = [scene for scene in document.get("scenes") or [] if isinstance(scene, dict)]
    # The scene each planned cut brings in, named as ``FrameOwners`` names it.
    coming = [
        str(scene.get("id") or f"scene {index + 1}")
        for index, scene in enumerate(scenes)
        if index and float((scene.get("transition_in") or {}).get("duration") or 0.0) <= 0
    ]
    for index, planned in enumerate(cut_times(document)):
        first = max(floor, math.floor((planned - reach) * fps))
        last = min(math.ceil(seconds * fps) - 1, math.ceil((planned + reach) * fps))
        measured = None
        if last - first >= 3:
            raw = await encoder.gray_frames(
                final_path,
                start=first / fps,
                seconds=(last - first + 1) / fps,
                fps=round(fps),
                size=(width, height),
                out_path=f"{final_path}.cut-search-{index}.gray",
            )
            frames = [np.frombuffer(chunk, dtype=np.uint8).astype(np.float32) for chunk in raw]
            changes = [float(np.abs(b - a).mean()) for a, b in pairwise(frames)]
            if (frame := cut_frame(changes, first)) is not None:
                measured = frame / fps
                anchors.append((planned, measured))
                floor = frame + 1
        cuts.append(
            {
                "planned": round(planned, 3),
                "measured": None if measured is None else round(measured, 3),
                "scene": coming[index] if index < len(coming) else None,
            }
        )
    return Timeline(retimed(document, anchors, fps=fps, seconds=seconds), cuts)


#: Why a join the MP4 was not read to cut at is left unjudged (:attr:`Timeline.placed`).
PLACED = "placed between the cuts read on the MP4, no change standing out near it: not judged as a cut"


async def check_cuts(
    final_path: str, document: dict, *, size: tuple[int, int], offset: float = 0.0, seconds: float | None = None
) -> list[Finding]:
    """The ``double_image`` findings of the cut joins *final_path* plays (:func:`read_cuts`)."""
    return (await read_cuts(final_path, document, size=size, offset=offset, seconds=seconds)).findings


async def read_cuts(
    final_path: str,
    document: dict,
    *,
    size: tuple[int, int],
    offset: float = 0.0,
    seconds: float | None = None,
    placed: set[str] | frozenset[str] = frozenset(),
) -> CutCheck:
    """The cut joins *final_path* plays, read at the document's frame rate on grey copies *size* pixels wide and high,
    with their ``double_image`` findings; *offset* and *seconds*: the part of *document* the MP4 plays (a preview's);
    *placed*: the scenes whose join was placed, not read on the MP4 (:attr:`Timeline.placed`), listed as not read
    and never judged: the frames around a placed join may be one scene's alone (issue #3137)."""
    owners = FrameOwners.of(document)
    fps = owners.fps
    first = round(offset * fps)
    end = None if seconds is None else first + int(seconds * fps)
    check = CutCheck(fps)
    readable = [join for join in cut_joins(owners, first=first, end=end) if join.after not in placed]
    stop = owners.total if end is None else min(end, owners.total)
    for join in all_cut_joins(owners):
        if join in readable:
            continue
        if join.frame <= first or join.frame >= stop:
            # A join the MP4 does not play across (a preview starting on it, or of another part): neither read nor missed.
            continue
        why = PLACED if join.after in placed else "too close to the start or end of the MP4"
        check.skipped.append({"frame": join.frame, "scenes": [join.before, join.after], "why": why})
    return await _read_joins(final_path, check, readable, fps=fps, size=size, offset=offset)


async def _read_joins(
    final_path: str, check: CutCheck, readable: list[Join], *, fps: float, size: tuple[int, int], offset: float
) -> CutCheck:
    """*check* with each of the *readable* joins read on *final_path* and judged."""
    from app.services.video_studio import encoder

    for join in readable:
        raw = await encoder.gray_frames(
            final_path,
            start=max(0.0, (join.frame - BEFORE) / fps - offset),
            seconds=(BEFORE + AFTER + 1) / fps,
            fps=round(fps),
            size=size,
            out_path=f"{final_path}.cut-{join.frame}.gray",
        )
        frames = [np.frombuffer(chunk, dtype=np.uint8).reshape(size[1], size[0]) for chunk in raw]
        scenes = [join.before, join.after]
        if len(frames) < BEFORE + AFTER + 1:
            check.skipped.append(
                {"frame": join.frame, "scenes": scenes, "why": "fewer frames decoded than the join needs"}
            )
            continue
        check.joins.append(
            {"frame": join.frame, "seconds": round(max(0.0, join.frame / fps - offset), 3), "scenes": scenes}
        )
        if (finding := judge(join, frames, fps, offset=offset)) is not None:
            check.findings.append(finding)
    return check
