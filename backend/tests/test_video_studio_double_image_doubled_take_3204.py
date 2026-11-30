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
distinct pictures around it, never against its own repeat, so a move's first frame is no mix (issue #3204)."""

from __future__ import annotations

import numpy as np
import pytest
from scipy.ndimage import gaussian_filter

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


def test_the_quality_report_version_is_bumped() -> None:
    assert quality.QUALITY_REPORT_VERSION >= 66
