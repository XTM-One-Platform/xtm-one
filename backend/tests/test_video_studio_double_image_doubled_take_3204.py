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

"""A 60 fps render of a 30 fps take shows each take frame twice: the double_image watch judges a frame against the
distinct pictures around it, never against its own repeat, so a move's first frame is no mix (issue #3204).

Reopened: a move's first take frame (the page eased in by about a pixel) still read as a small mix of the held
picture and the next, farther take frame, at 60 fps and at 30 fps; a caption pill fading in over a still page and a
slow drift of a hold read as mixes too. Each is now one picture (moved, an overlay fade, a drifting hold) and a drawn
blend of two take frames is still a double image."""

from __future__ import annotations

import numpy as np
import pytest
from scipy.ndimage import gaussian_filter, map_coordinates

from app.services.video_studio import double_frames, quality

H, W = 108, 192
SCENE = {"type": "recording", "id": "s1"}


def _page(seed: int, rows: int = H * 4) -> np.ndarray:
    rng = np.random.default_rng(seed)
    page = np.full((rows, W), 235.0)
    for y in range(4, rows - 6, 9):
        x = 4
        while x < W - 10:
            width = int(rng.integers(4, 18))
            page[y : y + 3, x : x + width] = 60
            x += width + int(rng.integers(3, 6))
    return page


PAGE = _page(3204)


def _view(scrolled: int) -> np.ndarray:
    return np.asarray(gaussian_filter(PAGE[scrolled : scrolled + H], 0.6), dtype=np.float64)


def _encoded(frame: np.ndarray, rng: np.random.Generator, noise: float = 0.3) -> np.ndarray:
    return np.clip(frame + rng.normal(0.0, noise, frame.shape), 0, 255).astype(np.float32)


def _doubled(take: list[np.ndarray], rng: np.random.Generator) -> list[np.ndarray]:
    """Each take frame drawn on two render frames, the second encoded again (a 30 fps take in a 60 fps render)."""
    return [_encoded(picture, rng) for picture in take for _ in range(2)]


def _hits(frames: list[np.ndarray]) -> list[list[float]]:
    watch = double_frames.DoubleWatch()
    for count, frame in enumerate(frames):
        watch.feed(frame, count, SCENE)
    return watch.hits


def _scroll_after_hold(step: int = 3) -> list[np.ndarray]:
    """A take held for ten frames, then scrolling *step* px a frame, as a page scroll starting mid-scene."""
    return [_view(40)] * 10 + [_view(40 + step * k) for k in range(1, 15)]


def test_a_doubled_take_scrolling_after_a_hold_raises_no_double_image() -> None:
    assert _hits(_doubled(_scroll_after_hold(), np.random.default_rng(1))) == []


def test_a_frame_repeating_the_one_before_it_is_never_judged_against_it() -> None:
    rng = np.random.default_rng(2)
    hold, moved = _encoded(_view(40), rng), _encoded(_view(46), rng)
    # Without the repeat folded, the first moved frame sits between the hold and its own repeat.
    assert _hits([hold, hold, moved, moved + 0.05, moved]) == []


def test_a_real_drawn_blend_in_a_doubled_take_is_still_a_double_image() -> None:
    take = _scroll_after_hold()
    at = 14
    take[at] = 0.5 * take[at - 1] + 0.5 * take[at + 1]
    hits = _hits(_doubled(take, np.random.default_rng(3)))
    assert [int(hit[0]) for hit in hits] == [2 * at]
    assert hits[0][1] == pytest.approx(0.5, abs=0.05)


def test_a_real_drawn_blend_on_one_render_frame_is_still_a_double_image() -> None:
    rng = np.random.default_rng(4)
    # Two take frames 6 px apart blended on the repeat of the first: a blend drawn at the render's own rate.
    frames = _doubled(_scroll_after_hold(step=6), rng)
    at = 2 * 14 + 1
    frames[at] = 0.5 * frames[at - 1] + 0.5 * frames[at + 1]
    assert [int(hit[0]) for hit in _hits(frames)] == [at]


SOFT = gaussian_filter(PAGE, 0.6)
OTHER = gaussian_filter(_page(9), 0.6)


def _eased(down: float, right: float = 0.0, push: float = 1.0, page: np.ndarray = SOFT) -> np.ndarray:
    """The page scrolled by a fraction of a pixel (a scroll easing in), shifted sideways or pushed about the centre."""
    yy, xx = np.mgrid[0:H, 0:W].astype(float)
    cy, cx = H / 2, W / 2
    rows = cy + (yy - cy) / push + 40 + down
    return np.asarray(map_coordinates(page, [rows, cx + (xx - cx) / push + right], order=3, mode="nearest"))


def _onset(rate_double: bool) -> list[np.ndarray]:
    """A hold, then a scroll easing in: 0.3 px, then 1.2 px, 3 px and on (each take frame twice at 60 fps)."""
    take = [_eased(0.0)] * 8 + [_eased(y) for y in (0.3, 1.2, 3.0, 5.4, 8.4, 12.0)]
    rng = np.random.default_rng(32040)
    return _doubled(take, rng) if rate_double else [_encoded(picture, rng) for picture in take]


@pytest.mark.parametrize("rate_double", [True, False], ids=["60fps", "30fps"])
def test_a_scroll_easing_in_after_a_hold_raises_no_double_image(rate_double: bool) -> None:
    assert _hits(_onset(rate_double)) == []


def test_a_move_first_frame_reads_as_one_picture_moved_not_a_mix() -> None:
    rng = np.random.default_rng(5)
    read = double_frames.read_blend(*(_encoded(_eased(y), rng, 1.5) for y in (0.0, 0.3, 1.2)))
    assert read is not None and read.mixed and not read.double
    assert read.excused is not None
    assert read.moved is not None and read.moved <= double_frames.MOVED_WINS


@pytest.mark.parametrize("step", [2, 3, 6])
@pytest.mark.parametrize("mix", [0.2, 0.5, 0.8])
def test_a_drawn_blend_of_two_take_frames_is_never_read_as_one_picture_moved(step: int, mix: float) -> None:
    rng = np.random.default_rng(6)
    one, other = _eased(0.0), _eased(float(step))
    read = double_frames.read_blend(
        _encoded(one, rng, 1.5), _encoded((1 - mix) * one + mix * other, rng, 1.5), _encoded(other, rng, 1.5)
    )
    assert read is not None and read.excused is None
    assert read.moved is not None and read.moved > 5 * double_frames.MOVED_WINS
    if step >= 3:
        assert read.double


@pytest.mark.parametrize("mix", [0.2, 0.5, 0.8])
def test_a_drawn_blend_at_a_cut_is_still_a_double_image(mix: float) -> None:
    rng = np.random.default_rng(7)
    one, other = _eased(0.0), _eased(0.0, page=OTHER)
    read = double_frames.read_blend(
        _encoded(one, rng, 1.5), _encoded((1 - mix) * one + mix * other, rng, 1.5), _encoded(other, rng, 1.5)
    )
    assert read is not None and read.excused is None and read.double


def _caption(alpha: float) -> np.ndarray:
    """A dark caption pill with a line of light text burned in over the page at opacity *alpha*."""
    out = _eased(0.0)
    pill = (slice(94, 102), slice(55, 137))
    out[pill] = (1 - alpha) * out[pill] + alpha * 30.0
    rng = np.random.default_rng(8)
    text = np.zeros((H, W), dtype=bool)
    x = 58
    while x < 134:
        width = int(rng.integers(2, 6))
        text[96:99, x : x + width] = True
        x += width + int(rng.integers(2, 4))
    out[text] = (1 - alpha) * out[text] + alpha * 240.0
    return out


@pytest.mark.parametrize("alphas", [(0.0, 0.3, 1.0), (0.0, 0.68, 1.0), (0.2, 0.5, 0.8)])
def test_a_caption_fading_in_over_a_still_page_is_an_overlay_fade(alphas: tuple[float, float, float]) -> None:
    rng = np.random.default_rng(9)
    read = double_frames.read_blend(*(_encoded(_caption(alpha), rng, 0.5) for alpha in alphas))
    assert read is not None and not read.double and not read.one_sided
    if read.mixed:
        assert read.excused == double_frames.OVERLAY_FADE


def test_a_caption_fade_over_a_still_page_raises_no_double_image_in_the_watch() -> None:
    rng = np.random.default_rng(10)
    frames = [_encoded(_caption(alpha), rng, 0.5) for alpha in (0.0, 0.0, 0.15, 0.35, 0.55, 0.8, 1.0, 1.0)]
    assert _hits(frames) == []


def test_a_slow_steady_drift_raises_no_double_image() -> None:
    """A hold drifting a tenth of a pixel and a little push a frame: every frame is the mean of its neighbours."""
    rng = np.random.default_rng(11)
    frames = [_encoded(_eased(0.25 * k, 0.15 * k, 1.0 + 0.002 * k), rng, 1.0) for k in range(17)]
    assert _hits(frames) == []


def test_the_quality_report_version_is_bumped() -> None:
    assert quality.QUALITY_REPORT_VERSION >= 67
