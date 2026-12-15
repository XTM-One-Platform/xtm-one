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

"""A recording frame drawn as two pictures at once, anywhere in a render (point 4).

A recording scene shows one take frame per output frame (``compositor_page.frameSource``). The take-level
checks (``scroll_pacing.double_image_score``) read a take and the camera's keyframes; nothing read the encoded
render, so a blend made anywhere further down the pipeline (a retime, a camera move, a hold, a transition drawn inside
the scene) reached the audience with every gate green.

This check reads the finished MP4 only - the grey frames the frozen-picture watch already decodes
(``frame_freeze.check_frames``) - over every frame of every ``recording`` scene, a render's and a scene preview's:
a frame is a double image when

* it is a blend of the frames on either side of it: the least-squares mix ``before + blend * (after - before)``
  leaves under :data:`MAX_RESIDUAL` of their difference unexplained, with *blend* inside :data:`BLEND_RANGE` (a
  frame equal to one of them, or a page that moves on between them, is no mix of the two), and
* it draws the edges each neighbour has of its own (:data:`MIN_SHARE` of both sets), the two pictures told apart by
  at least :data:`MIN_OWN_EDGES` edge pixels each (a cursor, a caret, a small fade of one control are never judged).

Content drawn on one side only - text appearing where a small spinner stood - leaves the other neighbour too few
edges of its own to be judged so; a watch told to read such pairs (``DoubleWatch(appearing=True)``, the scene
preview's read of a take's synthesised spans, ``double_take``) judges the frame on the drawing side's edges alone
(:attr:`Blend.drawn`) when the two neighbours differ by such an appearance (``transition_pacing.appeared``, #10100).

A held frame drifting in (``compositor_page.heldDrift``) is the mean of its neighbours by construction, and an overlay
fading over a hold (a lower third, a caption, a badge) changes its opacity alone: neither is two pictures. A mix whose
neighbours differ by a small push about the centre (:data:`DRIFT_EXPLAINED`, :data:`DRIFT_PIXELS`), or by a change
over under :data:`OVERLAY_AREA` of the frame whose edges run alike (:data:`COHERENT`), is excused
(:attr:`Blend.excused`, :attr:`DoubleWatch.excused`) and the quality report says why (:func:`excused`, #3136); a blend
of two take frames (a scroll step, a page swap, a cut) is still judged.

A run of such frames is one ``double_image`` finding with its time, its scene and the frame at its strongest blend,
outside every blended transition, every declared transition in and the video's own fades; three frames of the
same scene are compared, never across a cut. A frame repeating the one before it (a 30 fps take in a 60 fps render
shows each take frame twice) is folded into it: a frame is judged against the distinct pictures around it, the take's
rate, never against its own repeat (:data:`REPEAT_LEVELS`, #3204). A mix that one neighbour moved by a shift and a
push explains better (:data:`MOVED_WINS`: a move's first take frame, eased in by a pixel), a drift that shifts as well
as pushes, and a change inside a small box (:data:`OVERLAY_BOX`: a caption pill fading over a still page) are one
picture, excused and said (#3204 reopened).

On the watch's grey copy a move of a fraction of its pixel and a small mix of two pictures are the same signal, so
every frame read as a double image is read again at the render's own size before it is a finding
(:func:`confirm`): a frame as sharp as its neighbours where they differ (:func:`sharpness`, :data:`SHARP_ONE`) is one
sharp picture moved or pushed a little (a scroll's onset, a slow drift under a fading caption), excused and said;
a blend of two pictures draws each at a share of its contrast and reads far softer (#3204 reopened again).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from app.services.video_studio.render_checks import (DOUBLE_IMAGE, WARN,
                                                     Finding, clock)

logger = logging.getLogger(__name__)

#: The scenes read: a recording's take frames are the only pictures that must never be two at once.
READ_TYPES = frozenset({"recording"})
#: Grey levels of a softened gradient that make an edge; a blend draws each picture's at its share of their contrast,
#: so the frame's own are read at :data:`FAINT` of it.
EDGE_LEVELS = 8.0
FAINT = 0.3
#: The fewest edge pixels each neighbour must have of its own, on the watch's grey copy, for the frame to be judged.
MIN_OWN_EDGES = 40
#: The smaller share of the two sets of own edges the frame must draw.
MIN_SHARE = 0.5
#: The mix of the two neighbours a double image is: under the first or past the last, one picture reads alone.
BLEND_RANGE = (0.15, 0.85)
#: The share of the neighbours' difference (root of the energies) a mix of the two may leave unexplained: a blend
#: reads about 0.02 (the encoder's noise), a page that moves on between its neighbours 0.5 and more.
MAX_RESIDUAL = 0.25
#: How alike the neighbours' edges must run where they differ for a mix of the two to be one picture: the same picture
#: at another opacity (an overlay's fade) or pushed in (a drifting hold) reads 0.55 and more, two take frames (a
#: scroll step of 2 px or more, a cut) 0.2 and less (#3136).
COHERENT = 0.45
#: Under this share of the frame changing between the neighbours, what changes is an overlay, not the held picture.
OVERLAY_AREA = 0.2
#: A held frame drifting in: a push about the centre and a shift explain this share of the neighbours' change,
#: moving their corners by at most :data:`DRIFT_PIXELS` and the page by at most :data:`DRIFT_SHIFT` pixels of the
#: watch's grey copy (a cut: under 0.1 explained; a scroll step of 2 px or more is no drift, #3204 reopened).
DRIFT_EXPLAINED = 0.8
DRIFT_PIXELS = 6.0
DRIFT_SHIFT = 1.5
#: The farthest a page is looked for when the frame is read as one neighbour moved (watch pixels).
MOVE_REACH = 12.0
#: A frame read as one neighbour moved (a shift and a push) leaving at most this share of what the best mix of the
#: two leaves is one picture: a move's first take frame reads 0.2 to 0.6, a drawn blend of two take frames 7 and more
#: (#3204 reopened).
MOVED_WINS = 0.8
#: Under this share of the frame, the box around everything that changes between the neighbours is an overlay (a
#: caption pill, a badge) fading over a still page, whatever edges it draws (#3204 reopened): one caption giving way
#: to the next draws edges of its own on both sides, yet the page outside the box is one held picture (#3204, v70).
#: A page step, a scroll or a cut changes far more of the frame.
OVERLAY_BOX = 0.08
#: The share of the changing pixels left out on each side of that box (:func:`_box`).
BOX_TRIM = 0.01
#: Why a frame read as a mix is excused: what the quality report says.
OVERLAY_FADE = "an overlay fading over a held picture (lower third, caption, badge)"
DRIFTING_HOLD = "a held frame drifting in, one sharp picture"
MOVED_PICTURE = "one picture moved a little, not two pictures mixed"
SHARP_PICTURE = "one sharp picture at full size, moved or pushed a fraction of a pixel, not two pictures mixed"
DIMMED_HOLD = "a held picture dimming or lighting under a fading layer (a highlight, a click ring), one picture"
#: A held page under a dim layer fading in or out (a highlight dimming all but its target, #3533 H4): the neighbours
#: differ by one gain and one lift over the page, the pixels an overlay draws left out. A gain this far from 1 at
#: least (a highlight's dim mid-fade reads 0.95 to 0.98 a frame) and at most :data:`DIM_GAIN_REACH` from it, fitted
#: on at least :data:`DIM_EXPLAINED` of the change with under :data:`OVERLAY_AREA` of the frame left out, is one
#: picture dimming; a scroll step reads a gain under 0 and a cut about -0.5, and a page step is never one gain.
DIM_GAIN_MIN = 0.01
DIM_GAIN_REACH = 0.5
DIM_EXPLAINED = 0.5
#: The widest a frame read as a double image is read again at (:func:`confirm`): the render's own size up to this.
CONFIRM_WIDTH = 1920
#: A frame drawing at least this share of its neighbours' detail where they differ (:func:`sharpness`) is one sharp
#: picture: a scroll's onset or a slow drift reads 0.9 to 1.05 at full size, a blend of two take frames 0.75 and less
#: (an 18% mix 0.65 to 0.73, an even mix about 0.5), #3204 reopened again.
SHARP_ONE = 0.85
#: The most frames read as a double image read again at full size in one watch; the rest stay findings.
MAX_CONFIRMED = 24
#: The mean grey difference under which a frame is the picture before it shown again: a render at twice its take's
#: rate shows each take frame on two frames (0.1 and less between them), while a page step reads 1 and more (#3204).
REPEAT_LEVELS = 0.5
#: Two double frames with at most this many watch frames between them are one run, one finding.
RUN_GAP = 1
#: What to change for a double image.
REMEDY = (
    "the frame shows two pictures of the page at once: preview the scene again, and report the render with this frame "
    "if it still draws one (a retime, a camera move or a hold blended two take frames)"
)


def _edges(picture: Any, levels: float) -> Any:
    from scipy.ndimage import gaussian_filter

    dy, dx = np.gradient(gaussian_filter(picture, 1.0))
    return np.hypot(dy, dx) > levels


@dataclass(frozen=True)
class Blend:
    """How a frame reads against its two neighbours: the mix of the two it is, what that mix leaves unexplained and
    the share of each neighbour's own edges it draws (``None``: too few own edges to tell)."""

    blend: float
    residual: float
    share: float | None
    #: The share of the drawing neighbour's own edges the frame draws when the other has too few of its own (content
    #: drawn on one side only); ``None`` otherwise.
    drawn: float | None = None
    #: How alike the neighbours' edges run where they differ (``None``: they differ nowhere an edge tells), and the
    #: share of the frame that differs (:func:`_coherence`).
    coherence: float | None = None
    area: float = 1.0
    #: How much of the neighbours' change a push in about the centre and a shift explain, and the pixels the push
    #: moves the corners by (:func:`_zoom_fit`).
    zoom: tuple[float, float] = (0.0, 0.0)
    #: The pixels that shift moves the page by.
    shift: float = 0.0
    #: The share of the frame the box around the neighbours' change covers (:func:`_coherence`).
    box: float = 1.0
    #: What the frame read as one neighbour moved leaves, over what the mix leaves (:func:`_moved_against_mixed`;
    #: ``None``: not read, the frame is no mix).
    moved: float | None = None
    #: How the neighbours read as one picture under a dim layer (:func:`_dim_fit`: explained share, gain, area left
    #: out; ``None``: not read, the frame is no mix).
    dim: tuple[float, float, float] | None = None

    @property
    def dimmed(self) -> bool:
        """The neighbours are one held picture under a dim layer fading (:data:`DIMMED_HOLD`)."""
        return self.dim is not None and dims(*self.dim)

    @property
    def mixed(self) -> bool:
        """Fitted as a mix of its neighbours (blend and residual), before its edges and sharpness are weighed."""
        low, high = BLEND_RANGE
        return low < self.blend < high and self.residual < MAX_RESIDUAL

    @property
    def excused(self) -> str | None:
        """Why a frame read as a mix is one picture (:data:`OVERLAY_FADE`, :data:`DRIFTING_HOLD`), else ``None``.

        A push about the centre that explains the change is a drifting hold whatever the edges say: a push of a pixel
        or more gives both neighbours edges of their own, while a page step or a cut is never fitted by one scale
        (#3136 reopened). An overlay fade never leaves both neighbours with edges of their own (:attr:`share` read):
        two take frames (a page step, a cut) do. A render's frames also excuse a caption changeover
        (:attr:`excused_in_render`)."""
        if not self.mixed:
            return None
        explained, pushed = self.zoom
        if explained >= DRIFT_EXPLAINED and pushed <= DRIFT_PIXELS and self.shift <= DRIFT_SHIFT:
            return DRIFTING_HOLD
        if self.moved is not None and self.moved <= MOVED_WINS:
            return MOVED_PICTURE
        if self.share is not None:
            return None
        if self.box < OVERLAY_BOX:
            return OVERLAY_FADE
        if self.area < OVERLAY_AREA and self.coherence is not None and self.coherence >= COHERENT:
            return OVERLAY_FADE
        return None

    @property
    def excused_in_render(self) -> str | None:
        """:attr:`excused`, and on a render's frames (:class:`DoubleWatch`) a change inside a small box
        (:data:`OVERLAY_BOX`) whatever edges either side draws: one caption giving way to the next over a held picture
        (#3204, v70). Kept off :attr:`excused` and :attr:`double`: a take's keyframe painted mid-fade inside a small box
        is still a painted blend the transition pacing drops (``transition_pacing``, #10039)."""
        why = self.excused
        if why is None and self.mixed and self.box < OVERLAY_BOX:
            return OVERLAY_FADE
        if why is None and self.mixed and self.dimmed:
            return DIMMED_HOLD
        return why

    @property
    def double(self) -> bool:
        low, high = BLEND_RANGE
        return (
            self.excused is None
            and self.share is not None
            and self.share >= MIN_SHARE
            and low < self.blend < high
            and self.residual < MAX_RESIDUAL
        )

    @property
    def one_sided(self) -> bool:
        """A mix of two neighbours one of which draws content the other has not (a spinner, then a panel's text)."""
        low, high = BLEND_RANGE
        return (
            self.excused is None
            and self.drawn is not None
            and self.drawn >= MIN_SHARE
            and low < self.blend < high
            and self.residual < MAX_RESIDUAL
        )


def read_blend(before: Any, frame: Any, after: Any) -> Blend | None:
    """*frame* (grey arrays, any numeric type) read as a mix of *before* and *after*; ``None`` when the two are the
    same picture (nothing to tell apart)."""
    from scipy.ndimage import binary_dilation

    a = np.asarray(before, dtype=np.float32)
    f = np.asarray(frame, dtype=np.float32)
    b = np.asarray(after, dtype=np.float32)
    diff = b - a
    energy = float((diff * diff).sum())
    if energy <= 1e-6:
        return None
    blend = float(((f - a) * diff).sum() / energy)
    rest = f - a - blend * diff
    residual = float(np.sqrt(float((rest * rest).sum()) / energy))
    coherence, area, box = _coherence(a, b)
    explained, pushed, shift = _zoom_fit(a, b)
    zoom = (explained, pushed)
    low, high = BLEND_RANGE
    mixed = low < blend < high and residual < MAX_RESIDUAL
    moved = _moved_against_mixed(a, f, b, blend) if mixed else None
    extra = {"shift": shift, "box": box, "moved": moved, "dim": _dim_fit(a, b) if mixed else None}
    first, second = _edges(a, EDGE_LEVELS), _edges(b, EDGE_LEVELS)
    only_first = first & ~binary_dilation(second, iterations=2)
    only_second = second & ~binary_dilation(first, iterations=2)
    seen = binary_dilation(_edges(f, EDGE_LEVELS * FAINT), iterations=1)
    if int(only_first.sum()) < MIN_OWN_EDGES or int(only_second.sum()) < MIN_OWN_EDGES:
        drawing = only_first if int(only_first.sum()) >= int(only_second.sum()) else only_second
        drawn = float(seen[drawing].mean()) if int(drawing.sum()) >= MIN_OWN_EDGES else None
        return Blend(blend, residual, None, drawn, coherence, area, zoom, **extra)
    share = min(float(seen[only_first].mean()), float(seen[only_second].mean()))
    return Blend(blend, residual, share, None, coherence, area, zoom, **extra)


def _coherence(a: Any, b: Any) -> tuple[float | None, float, float]:
    """How alike the edges of *a* and *b* run where the two differ (the normalised correlation of their gradients,
    ``None`` when they differ nowhere an edge tells), the share of the frame that differs, and the share the box around
    it covers: the same picture at another opacity or pushed in a little reads near 1, two pictures (a scroll step, a
    cut) far under it; a caption fading over a still page changes inside a small box."""
    from scipy.ndimage import binary_dilation, gaussian_filter

    soft_a, soft_b = gaussian_filter(a, 1.0), gaussian_filter(b, 1.0)
    where = binary_dilation(np.abs(soft_b - soft_a) > EDGE_LEVELS, iterations=2)
    area = float(where.mean())
    box = _box(where)
    if int(where.sum()) < MIN_OWN_EDGES:
        return None, area, box
    ay, ax = np.gradient(soft_a)
    by, bx = np.gradient(soft_b)
    ay, ax, by, bx = ay[where], ax[where], by[where], bx[where]
    norm = float(np.sqrt(float((ay * ay + ax * ax).sum()) * float((by * by + bx * bx).sum())))
    return (float((ay * by + ax * bx).sum()) / norm if norm > 1e-6 else None), area, box


def _box(where: Any) -> float:
    """The share of the frame the box around the pixels *where* covers (0 when there are none), its edges at the
    :data:`BOX_TRIM` quantiles: a few stray pixels (a pointer, the encoder's noise) far from a caption never stretch
    its box over the frame (#3204, v70)."""
    rows, cols = np.nonzero(where)
    if not rows.size:
        return 0.0
    low, high = BOX_TRIM, 1.0 - BOX_TRIM
    top, bottom = np.quantile(rows, [low, high])
    left, right = np.quantile(cols, [low, high])
    return float((bottom - top + 1) * (right - left + 1)) / float(where.size)


def overlay_box(before: Any, after: Any) -> float | None:
    """The share of the frame the box around everything that changes between *before* and *after* covers, ``None``
    when they are not of one size."""
    from scipy.ndimage import binary_dilation, gaussian_filter

    a, b = (np.asarray(x, dtype=np.float32) for x in (before, after))
    if a.shape != b.shape:
        return None
    return _box(binary_dilation(np.abs(gaussian_filter(b, 1.0) - gaussian_filter(a, 1.0)) > EDGE_LEVELS, iterations=2))


def _dim_fit(a: Any, b: Any) -> tuple[float, float, float]:
    """*b* read as *a* under one gain and one lift (a dim layer over the whole held page): the share of their change
    it explains, the gain, and the share of the frame left out as an overlay's (a ring, a caption) drawing."""
    explained, gain, keep = _fit_dim(a, b)
    return explained, gain, float((~keep).mean())


def _fit_dim(a: Any, b: Any) -> tuple[float, float, Any]:
    """:func:`_dim_fit` with the pixels the fit kept (a boolean mask of the frame's shape) instead of the share left
    out."""
    from scipy.ndimage import binary_dilation, gaussian_filter

    shape = np.shape(a)

    soft_a = gaussian_filter(np.asarray(a, dtype=np.float32), 1.0).ravel()
    soft_b = gaussian_filter(np.asarray(b, dtype=np.float32), 1.0).ravel()
    target = soft_b - soft_a
    columns = np.stack([soft_a, np.ones_like(soft_a)], axis=1)
    keep = np.ones(target.shape, dtype=bool)
    fit = np.zeros(2)
    for _ in range(3):
        if int(keep.sum()) < MIN_OWN_EDGES:
            return 0.0, 1.0, np.zeros(shape, dtype=bool)
        fit, *_ = np.linalg.lstsq(columns[keep], target[keep], rcond=None)
        rest = target - columns @ fit
        spread = max(1.0, float(np.sqrt(np.mean(rest[keep] ** 2))))
        keep = ~binary_dilation((np.abs(rest) > 4 * spread).reshape(shape), iterations=3).ravel()
    energy = float((target[keep] ** 2).sum())
    if energy <= 1e-6:
        return 0.0, 1.0, keep.reshape(shape)
    explained = 1.0 - float(((target - columns @ fit)[keep] ** 2).sum()) / energy
    return explained, 1.0 + float(fit[0]), keep.reshape(shape)


def dims(explained: float, gain: float, left_out: float) -> bool:
    """Whether a :func:`_dim_fit` reads one held picture under a dim layer fading (:data:`DIMMED_HOLD`)."""
    return explained >= DIM_EXPLAINED and DIM_GAIN_MIN <= abs(gain - 1.0) <= DIM_GAIN_REACH and left_out < OVERLAY_AREA


def dimmed(before: Any, after: Any) -> bool:
    """Whether *after* is *before* under a dim layer fading (full-size frames)."""
    a, b = (np.asarray(x, dtype=np.float32) for x in (before, after))
    return a.shape == b.shape and dims(*_dim_fit(a, b))


def _two_pictures_inside(a: Any, f: Any, b: Any, where: Any) -> bool:
    """Whether *f* blends two pictures inside the pixels *where* (those a dim fit left out as an overlay's): both
    neighbours draw edges of their own there (:data:`MIN_OWN_EDGES` each) and *f* draws :data:`MIN_SHARE` of each
    set. An overlay fading in or out draws its edges on one side only; a page change in a small region draws both."""
    from scipy.ndimage import binary_dilation

    first, second = _edges(a, EDGE_LEVELS) & where, _edges(b, EDGE_LEVELS) & where
    only_first = first & ~binary_dilation(second, iterations=2)
    only_second = second & ~binary_dilation(first, iterations=2)
    if int(only_first.sum()) < MIN_OWN_EDGES or int(only_second.sum()) < MIN_OWN_EDGES:
        return False
    seen = binary_dilation(_edges(f, EDGE_LEVELS * FAINT), iterations=1)
    return min(float(seen[only_first].mean()), float(seen[only_second].mean())) >= MIN_SHARE


def _held_step(a: Any, b: Any) -> bool:
    """Whether *b* is *a* under one gain and one lift, the dim's step between them at most :data:`DIM_GAIN_REACH`
    (no minimum: one frame of a slow fade dims under a percent), or *a* shown again outside an overlay's pixels."""
    explained, gain, left_out = _dim_fit(a, b)
    if left_out >= OVERLAY_AREA or abs(gain - 1.0) > DIM_GAIN_REACH:
        return False
    return explained >= DIM_EXPLAINED or (explained == 0.0 and gain == 1.0)


def dimmed_through(before: Any, middle: Any, after: Any) -> bool:
    """Whether *before*, *middle* and *after* (full-size frames, :func:`confirm`) are one held picture under a dim
    layer fading: the neighbours read as one dimmed picture (:func:`dimmed`) and the middle frame itself steps from
    each by one gain and one lift, so a frame that blends a page step under the dim is never excused by its
    neighbours alone (#3533 review); inside the pixels the fit leaves out as an overlay's, the middle frame must not
    blend two pictures (:func:`_two_pictures_inside`), so a page change in a small region is never read as a ring or
    a caption fading (#3533 second review)."""
    a, f, b = (np.asarray(x, dtype=np.float32) for x in (before, middle, after))
    if not a.shape == f.shape == b.shape:
        return False
    explained, gain, keep = _fit_dim(a, b)
    if not dims(explained, gain, float((~keep).mean())):
        return False
    if _two_pictures_inside(a, f, b, ~keep):
        return False
    return _held_step(a, f) and _held_step(f, b)


def _zoom_fit(a: Any, b: Any) -> tuple[float, float, float]:
    """How much of the change from *a* to *b* a push in or out about the centre and a small shift explain (the
    optical-flow fit of one scale and one translation, the pixels an overlay changes left out), the pixels that push
    moves the corners by and the pixels the shift moves the page by."""
    from scipy.ndimage import binary_dilation, gaussian_filter

    soft_a, soft_b = gaussian_filter(a, 1.0), gaussian_filter(b, 1.0)
    gy, gx = np.gradient(0.5 * (soft_a + soft_b))
    height, width = a.shape
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    yy -= height / 2
    xx -= width / 2
    columns = np.stack([(gx * xx + gy * yy).ravel(), gy.ravel(), gx.ravel()], axis=1)
    target = (soft_a - soft_b).ravel()
    keep = np.ones(target.shape, dtype=bool)
    fit = np.zeros(3)
    for _ in range(2):
        if float((columns[keep] ** 2).sum()) <= 1e-6:
            return 0.0, 0.0, 0.0
        fit, *_ = np.linalg.lstsq(columns[keep], target[keep], rcond=None)
        rest = (target - columns @ fit).reshape(a.shape)
        spread = max(1.0, float(np.sqrt(np.mean(rest.ravel()[keep] ** 2))))
        outliers = binary_dilation(np.abs(rest) > 4 * spread, iterations=3).ravel()
        if outliers.mean() > OVERLAY_AREA:
            break
        keep = ~outliers
    energy = float((target[keep] ** 2).sum())
    if energy <= 1e-6:
        return 0.0, 0.0, 0.0
    explained = 1.0 - float(((target - columns @ fit)[keep] ** 2).sum()) / energy
    return explained, abs(float(fit[0])) * float(np.hypot(width / 2, height / 2)), float(np.hypot(fit[1], fit[2]))


def _page_shift(a: Any, b: Any) -> tuple[float, float]:
    """The whole-pixel shift taking *a* to *b* (phase correlation), ``(0, 0)`` past :data:`MOVE_REACH`."""
    cross = np.fft.rfft2(b - b.mean()) * np.conj(np.fft.rfft2(a - a.mean()))
    cross /= np.maximum(np.abs(cross), 1e-6)
    peak = np.fft.irfft2(cross, s=a.shape)
    dy, dx = np.unravel_index(int(np.argmax(peak)), peak.shape)
    height, width = a.shape
    dy = dy - height if dy > height // 2 else dy
    dx = dx - width if dx > width // 2 else dx
    if max(abs(dy), abs(dx)) > MOVE_REACH:
        return 0.0, 0.0
    return float(dy), float(dx)


def _moved_against_mixed(a: Any, f: Any, b: Any, blend: float) -> float | None:
    """What *f* read as one of its neighbours moved (a shift and a push about the centre, fitted by optical flow from
    the best whole-pixel shift) leaves, over what the mix of the two at *blend* leaves, on the frame inside the reach
    of the move: a move's first take frame is one picture moved a pixel or so, which a mix of a held picture and a
    farther one reads as a small blend (#3204 reopened). ``None`` when the frame is too small to tell."""
    from scipy.ndimage import gaussian_filter, map_coordinates

    a, f, b = (gaussian_filter(np.asarray(x, dtype=np.float32), 1.0) for x in (a, f, b))
    height, width = a.shape
    margin = int(MOVE_REACH) + 2
    if height <= 4 * margin or width <= 4 * margin:
        return None
    inner = (slice(margin, height - margin), slice(margin, width - margin))
    mix = (f - a - blend * (b - a))[inner]
    mixed = max(float(np.sqrt(np.mean(mix * mix))), 1e-3)
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    ry, rx = yy - height / 2, xx - width / 2
    best = np.inf
    for source in (a, b):
        fit = np.array([*_page_shift(source, f), 0.0])
        for _ in range(4):
            where = [height / 2 + ry * (1 + fit[2]) - fit[0], width / 2 + rx * (1 + fit[2]) - fit[1]]
            shown = map_coordinates(source, where, order=1, mode="nearest")
            gy, gx = np.gradient(shown)
            columns = np.stack([-gy[inner].ravel(), -gx[inner].ravel(), (gy * ry + gx * rx)[inner].ravel()], axis=1)
            step, *_ = np.linalg.lstsq(columns, (f - shown)[inner].ravel(), rcond=None)
            fit += step
            if max(abs(fit[0]), abs(fit[1])) > MOVE_REACH or abs(fit[2]) > 0.2:
                break
        where = [height / 2 + ry * (1 + fit[2]) - fit[0], width / 2 + rx * (1 + fit[2]) - fit[1]]
        rest = (f - map_coordinates(source, where, order=1, mode="nearest"))[inner]
        best = min(best, float(np.sqrt(np.mean(rest * rest))))
    return best / mixed


@dataclass
class DoubleWatch:
    """The watch over a render's frames, fed each frame the frozen-picture watch reads: keeps the last two frames of
    the recording scene on screen and judges the middle one once the third arrives (:attr:`hits`: ``[watch frame,
    blend, share]``; :attr:`excused`: ``[watch frame, why]`` for a frame read as a mix that is one picture)."""

    hits: list[list[float]] = field(default_factory=list)
    excused: list[list[Any]] = field(default_factory=list)
    #: Also judge a frame between two neighbours that differ by content drawn on one side only (#10100).
    appearing: bool = False
    #: Excuse a mix between neighbours that are one held picture under a dim layer (:data:`DIMMED_HOLD`): the render's
    #: watch only. The render-rate take check (``double_take.judge``) turns it off, a take frame blended under a dim
    #: stays judged as a double image (#3533 review).
    dimming: bool = True
    #: The distinct pictures kept: ``(first watch frame, last watch frame, scene id, picture)``, a picture repeated
    #: on the frames that follow it (a lower-rate take doubled by the render) kept once (#3204).
    _kept: list[tuple[int, int, Any, Any]] = field(default_factory=list)
    #: For each hit, the watch frames of the two pictures it was judged between: the last frame of the one before and
    #: the first of the one after (:func:`confirm` reads the three again at full size).
    around: dict[int, tuple[int, int]] = field(default_factory=dict)

    def feed(self, frame: Any, count: int, scene: dict) -> None:
        if scene.get("type") not in READ_TYPES:
            self._kept.clear()
            return
        scene_id = scene.get("id")
        if self._kept and (self._kept[-1][1] != count - 1 or self._kept[-1][2] != scene_id):
            # A frame not read, or another scene: never compared across it.
            self._kept.clear()
        picture = np.asarray(frame, dtype=np.float32)
        if self._kept and _repeats(self._kept[-1][3], picture):
            # The same picture again: the render shows one take frame on several of its frames. A frame is judged
            # against the distinct pictures around it, never against its own repeat (#3204).
            first, _, kept_id, kept = self._kept[-1]
            self._kept[-1] = (first, count, kept_id, kept)
            return
        self._kept.append((count, count, scene_id, picture))
        if len(self._kept) < 3:
            return
        (_, before_at, _, before), (middle, _, _, current), (after_at, _, _, after) = self._kept[-3:]
        del self._kept[0]
        read = read_blend(before, current, after)
        if read is None:
            return
        why = read.excused_in_render
        if why == DIMMED_HOLD and not self.dimming:
            why = None
        if why is not None:
            self.excused.append([middle, why])
            return
        if read.double:
            self.hits.append([middle, round(read.blend, 3), round(float(read.share or 0.0), 3)])
            self.around[middle] = (before_at, after_at)
        elif self.appearing and read.one_sided:
            from app.services.video_studio.transition_pacing import appeared

            if appeared(before, after):
                self.hits.append([middle, round(read.blend, 3), round(float(read.drawn or 0.0), 3)])
                self.around[middle] = (before_at, after_at)

    def restore(self, hits: list | None) -> None:
        self.hits = [
            [int(h[0]), float(h[1]), float(h[2])] for h in hits or [] if isinstance(h, list | tuple) and len(h) == 3
        ]

    def kept(self, at: int) -> list[list[float]]:
        """The hits judged before watch frame *at* (a checkpoint's)."""
        return [hit for hit in self.hits if hit[0] < at]

    def restore_excused(self, excused: list[Any] | None) -> None:
        self.excused = [[int(e[0]), str(e[1])] for e in excused or [] if isinstance(e, list | tuple) and len(e) == 2]

    def kept_excused(self, at: int) -> list[list[Any]]:
        """The frames excused before watch frame *at* (a checkpoint's)."""
        return [item for item in self.excused if item[0] < at]

    def restore_around(self, around: list[Any] | None) -> None:
        self.around = {
            int(a[0]): (int(a[1]), int(a[2])) for a in around or [] if isinstance(a, list | tuple) and len(a) == 3
        }

    def kept_around(self, at: int) -> list[list[int]]:
        """The neighbours of the hits judged before watch frame *at* (a checkpoint's)."""
        return [[middle, b, a] for middle, (b, a) in sorted(self.around.items()) if middle < at]


#: Reads frames of the render's MP4 by number (counted from the MP4's start): ``{number: grey picture}``, a frame it
#: could not read left out.
FrameReader = Callable[[list[int]], Awaitable[dict[int, Any]]]


def sharpness(before: Any, frame: Any, after: Any) -> float | None:
    """How much of its neighbours' fine detail *frame* draws where the two differ: its Laplacian energy there over
    the richer neighbour's, ``None`` when they differ nowhere an edge tells. One picture moved or pushed by a fraction
    of a pixel reads about 1; a blend of two pictures halves the contrast of each and reads far under it. The richer
    neighbour, not a mean of the two: an even mix of a sparse picture and a dense one draws about a quarter of their
    summed detail, which a geometric mean lets reach :data:`SHARP_ONE` once one has 9 times the other's detail; over
    the richer one it stays at 0.5 or less, so the frame must draw :data:`SHARP_ONE` of each neighbour's detail."""
    from scipy.ndimage import binary_dilation, gaussian_filter, laplace

    a, f, b = (np.asarray(x, dtype=np.float32) for x in (before, frame, after))
    if not a.shape == f.shape == b.shape:
        return None
    where = binary_dilation(np.abs(gaussian_filter(b, 1.0) - gaussian_filter(a, 1.0)) > EDGE_LEVELS, iterations=2)
    if int(where.sum()) < MIN_OWN_EDGES:
        return None

    def detail(picture: Any) -> float:
        return float((laplace(picture) ** 2)[where].mean())

    theirs = max(detail(a), detail(b))
    if theirs <= 1e-6:
        return None
    return detail(f) / theirs


async def confirm(watch: DoubleWatch, read: FrameReader, *, rate: float, fps: float) -> int:
    """Read each hit of *watch* again at the render's own size (*read*, the MP4 at *fps*; *watch* read it at
    *rate*): a frame whose neighbours differ only inside a small box (:data:`OVERLAY_BOX`, a caption giving way to the
    next over a held picture) is excused as an overlay (:data:`OVERLAY_FADE`), one whose neighbours are one held
    picture under a dim layer fading is excused as such (:data:`DIMMED_HOLD`, #3533), and one drawing :data:`SHARP_ONE` or
    more of its neighbours' detail is one sharp picture, moved from its hits to its excused frames
    (:data:`SHARP_PICTURE`). A hit restored from a checkpoint with no neighbours kept is
    read between the watch frames on either side of it. At most :data:`MAX_CONFIRMED` hits are read; a hit whose
    frames cannot be read stays a hit. Returns how many were excused."""
    scale = max(float(fps), 1.0) / max(float(rate), 1.0)

    def number(count: int) -> int:
        return round(count * scale)

    def neighbours(middle: int) -> tuple[int, int]:
        # A hit kept by a watch of an older release, resumed from its checkpoint, carries no neighbours: the watch
        # frames on either side of it are the distinct pictures around it, its rate the take's or under (#3204).
        return watch.around.get(middle) or (middle - 1, middle + 1)

    chosen = [hit for hit in watch.hits if int(hit[0]) > 0][:MAX_CONFIRMED]
    if not chosen:
        return 0
    wanted = sorted({number(c) for hit in chosen for c in (*neighbours(int(hit[0])), int(hit[0]))})
    try:
        pictures = await read(wanted)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.info("Double-image watch: frames not read again at full size: %s", exc)
        return 0
    why: dict[int, str] = {}
    for hit in chosen:
        middle = int(hit[0])
        before, after = neighbours(middle)
        frames = [pictures.get(number(c)) for c in (before, middle, after)]
        if any(picture is None for picture in frames):
            continue
        box = overlay_box(frames[0], frames[2])
        if box is not None and box < OVERLAY_BOX:
            why[middle] = OVERLAY_FADE
            continue
        if dimmed_through(*frames):
            why[middle] = DIMMED_HOLD
            continue
        measured = sharpness(*frames)
        if measured is not None and measured >= SHARP_ONE:
            why[middle] = SHARP_PICTURE
    if why:
        watch.hits = [hit for hit in watch.hits if int(hit[0]) not in why]
        watch.excused.extend([middle, why[middle]] for middle in sorted(why))
    return len(why)


def _repeats(kept: Any, picture: Any) -> bool:
    """Whether *picture* is *kept* shown again (under :data:`REPEAT_LEVELS` of mean grey difference)."""
    if kept.shape != picture.shape:
        return False
    return float(np.abs(picture - kept).mean()) < REPEAT_LEVELS


def excused(
    items: list[list[Any]], rate: float, document: dict[str, Any], *, offset: float = 0.0, shown: Any = None
) -> list[dict[str, Any]]:
    """What the quality report says of the frames read as a mix and excused (*items*: :attr:`DoubleWatch.excused`,
    read at *rate*): one entry per run of frames excused for the same reason, its scene, its time in the MP4 and why."""
    from app.services.video_studio.frame_freeze import Shown

    if not items:
        return []
    if shown is None:
        shown = Shown.of(document, float(document.get("fps") or rate), rate, offset=offset)
    runs: list[list[list[Any]]] = []
    for item in sorted(items, key=lambda e: e[0]):
        if runs and item[1] == runs[-1][-1][1] and item[0] - runs[-1][-1][0] <= RUN_GAP + 1:
            runs[-1].append(item)
        else:
            runs.append([item])
    out = []
    for run in runs:
        first, last = int(run[0][0]), int(run[-1][0])
        out.append(
            {
                "scene": shown.scene(first).get("id"),
                "at": round(first / rate, 3),
                "end": round((last + 1) / rate, 3),
                "frames": len(run),
                "because": str(run[0][1]),
            }
        )
    return out


def _excused(document: dict, start: float, end: float) -> bool:
    from app.services.video_studio.frame_freeze import blended_windows

    if any(a < end and start < b for a, b in blended_windows(document)):
        return True
    for scene in document.get("scenes") or []:
        scene_start = float(scene.get("start") or 0.0)
        seconds = float((scene.get("transition_in") or {}).get("duration") or 0.0)
        if seconds > 0 and scene_start < end and start < scene_start + seconds:
            return True
    return False


def _inside_excused(first: int, last: int, excused_frames: set[int]) -> bool:
    """The run of hits *first* to *last* sits inside a span of excused frames: one is excused on each side of it,
    within :data:`RUN_GAP` of it (the frames around it read as one picture, so it is one too)."""
    reach = RUN_GAP + 1
    before = any(first - step in excused_frames for step in range(1, reach + 1))
    after = any(last + step in excused_frames for step in range(1, reach + 1))
    return before and after


def findings(
    hits: list,
    rate: float,
    document: dict,
    *,
    offset: float = 0.0,
    shown: Any = None,
    excused: list[list[Any]] | None = None,
) -> list[Finding]:
    """A ``double_image`` finding for each run of double frames (*hits*: :attr:`DoubleWatch.hits`, read at *rate*)
    nothing in *document* blends, timed in the MP4 (*offset*: where it starts in *document*), its scene the one its
    strongest frame shows (*shown*: ``frame_freeze.Shown``), with that frame's encoded number (counted from the
    document's start, the preview's offset included) and its second in the MP4. A run inside a span of frames
    excused (*excused*: :attr:`DoubleWatch.excused`) is no finding (#3136 reopened)."""
    from app.services.video_studio.frame_freeze import Shown

    if not hits:
        return []
    if shown is None:
        shown = Shown.of(document, float(document.get("fps") or rate), rate, offset=offset)
    runs: list[list[list[float]]] = []
    for hit in sorted(hits, key=lambda h: h[0]):
        if runs and hit[0] - runs[-1][-1][0] <= RUN_GAP + 1:
            runs[-1].append(hit)
        else:
            runs.append([hit])
    excused_frames = {int(item[0]) for item in excused or [] if isinstance(item, list | tuple) and item}
    out: list[Finding] = []
    for run in runs:
        first, last = int(run[0][0]), int(run[-1][0])
        start, end = first / rate, (last + 1) / rate
        if _excused(document, start + offset, end + offset) or _inside_excused(first, last, excused_frames):
            continue
        strongest = max(run, key=lambda h: (min(h[1], 1 - h[1]), h[2]))
        count = int(strongest[0])
        scene = shown.scene(count)
        frame = shown.frame(count)
        at = count / rate
        out.append(
            Finding(
                DOUBLE_IMAGE,
                start,
                end,
                scene.get("id"),
                f"{len(run)} frame{'s' if len(run) > 1 else ''} of a {scene.get('type') or 'scene'} "
                f"{'draw' if len(run) > 1 else 'draws'} two pictures "
                f"at once ({clock(start)} to {clock(end)}), frame {frame} at {clock(at)} a {round(100 * strongest[1])}% "
                f"mix of the frames around it: {REMEDY}",
                WARN,
                {
                    "frames": len(run),
                    "frame": frame,
                    "frame_at": round(at, 3),
                    "blend": strongest[1],
                    "share": strongest[2],
                    "scene_type": scene.get("type"),
                },
                code="double_image",
                params={"frames": len(run), "start": clock(start), "end": clock(end)},
            )
        )
    return out
