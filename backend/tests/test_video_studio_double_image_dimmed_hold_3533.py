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

"""A highlight fading in over a held page dims the whole page a few percent a frame while its ring and the caption
fade in: the frame between reads as an even mix of its neighbours over half the frame, yet it is one held picture
under a fading layer, never two take frames blended (issue #3533, H4: the 'drawing path' double_image of a preview
whose take frame reads clean). A blend of two take frames is still a double image, dimmed or not."""

from __future__ import annotations

import numpy as np
import pytest

from app.services.video_studio import double_frames
from tests.test_video_studio_double_image_doubled_take_3204 import (
    BIG_H,
    BIG_W,
    _big,
    _confirmed,
    _encoded,
    _small,
    _two_captions,
)

RING = (slice(60, 100), slice(40, 400))


def _highlighted(level: float, down: float = 0.0) -> np.ndarray:
    """The held page scrolled *down* px, dimmed outside the ring at *level* (0: none, 1: the highlight's full dim of
    12%), the ring's border and the caption faded in at *level*."""
    out = _two_captions(0.0, level) if down == 0.0 else _big(down)
    inside = np.zeros((BIG_H, BIG_W), dtype=bool)
    inside[RING] = True
    out = np.where(inside, out, out * (1.0 - 0.12 * level))
    border = np.zeros((BIG_H, BIG_W), dtype=bool)
    border[RING[0].start : RING[0].start + 3, RING[1]] = True
    border[RING[0].stop - 3 : RING[0].stop, RING[1]] = True
    border[RING[0], RING[1].start : RING[1].start + 3] = True
    border[RING[0], RING[1].stop - 3 : RING[1].stop] = True
    return np.where(border, (1 - level) * out + level * 250.0, out)


def _fade_in() -> list[np.ndarray]:
    return [_highlighted(level) for level in (0.0, 0.0, 0.0, 0.25, 0.5, 0.75, 1.0, 1.0, 1.0)]


def test_the_neighbours_of_a_highlight_fading_in_read_as_one_dimmed_picture() -> None:
    explained, gain, left_out = double_frames._dim_fit(_small(_highlighted(0.25)), _small(_highlighted(0.75)))
    assert double_frames.dims(explained, gain, left_out)
    assert double_frames.dimmed(_highlighted(0.25), _highlighted(0.75))


@pytest.mark.parametrize("repeat", [1, 2], ids=["30fps", "60fps"])
def test_a_highlight_fading_in_over_a_held_page_raises_no_double_image(repeat: int) -> None:
    _, watch = _confirmed(_fade_in(), repeat)
    assert watch.hits == []


def test_a_mixed_frame_of_a_highlight_fade_is_excused_as_a_dimmed_hold() -> None:
    rng = np.random.default_rng(35331)
    before, middle, after = (_encoded(_small(_highlighted(level)), rng, 0.5) for level in (0.25, 0.5, 0.75))
    read = double_frames.read_blend(before, middle, after)
    assert read is not None and read.mixed
    assert read.excused_in_render in {double_frames.DIMMED_HOLD, double_frames.OVERLAY_FADE}


@pytest.mark.parametrize("step", [3, 12])
def test_a_scroll_step_is_never_one_dimmed_picture(step: int) -> None:
    assert not double_frames.dimmed(_big(0.0), _big(float(step)))
    assert not double_frames.dimmed(_big(0.0), _big(200.0))


@pytest.mark.parametrize("mix", [0.35, 0.5])
def test_a_drawn_blend_of_two_take_frames_under_a_dim_stays_a_double_image(mix: float) -> None:
    rng = np.random.default_rng(35332)
    one, other = _highlighted(0.5, down=0.0), _highlighted(0.5, down=12.0)
    before, middle, after = (_encoded(_small(p), rng, 0.5) for p in (one, (1 - mix) * one + mix * other, other))
    read = double_frames.read_blend(before, middle, after)
    assert read is not None and read.dim is not None and not read.dimmed
    assert read.excused_in_render is None and (read.double or read.one_sided)


def test_a_held_fade_reads_dimmed_through_its_middle_frame_at_full_size() -> None:
    assert double_frames.dimmed_through(_highlighted(0.25), _highlighted(0.5), _highlighted(0.75))


@pytest.mark.parametrize("mix", [0.35, 0.5])
def test_a_middle_frame_blending_a_page_step_is_not_excused_by_dimmed_neighbours(mix: float) -> None:
    """Review of #3543: the full-size confirm reads the middle frame too, never the neighbours alone."""
    before, after = _highlighted(0.25), _highlighted(0.75)
    stepped = _highlighted(0.5, down=12.0)
    middle = (1 - mix) * _highlighted(0.5) + mix * stepped
    assert double_frames.dimmed(before, after)
    assert not double_frames.dimmed_through(before, middle, after)


PANEL = (slice(160, 280), slice(420, 700))


def _panel_changed(level: float, down: float) -> np.ndarray:
    """The held page dimmed at *level*, a small panel of it (under :data:`double_frames.OVERLAY_AREA`) showing the
    page scrolled *down* px instead."""
    out = _highlighted(level)
    out[PANEL] = _highlighted(level, down=down)[PANEL]
    return out


@pytest.mark.parametrize("mix", [0.35, 0.5])
def test_a_small_region_page_blend_under_a_dim_is_not_excused(mix: float) -> None:
    """Second review of #3533: the pixels a dim fit leaves out as an overlay's are read too; a middle frame blending
    two pictures there is never one held picture."""
    before, after = _panel_changed(0.25, 0.0), _panel_changed(0.75, 40.0)
    middle = (1 - mix) * _panel_changed(0.5, 0.0) + mix * _panel_changed(0.5, 40.0)
    assert not double_frames.dimmed_through(before, middle, after)


def test_the_take_watch_never_excuses_a_dimmed_hold() -> None:
    """Review of #3543: the render-rate take check (``double_take.judge``) keeps the dim excuse off."""
    rng = np.random.default_rng(35333)
    frames = [_encoded(_small(_highlighted(level)), rng, 0.5) for level in (0.0, 0.25, 0.5, 0.75, 1.0)]
    render, take = double_frames.DoubleWatch(), double_frames.DoubleWatch(appearing=True, dimming=False)
    for count, frame in enumerate(frames):
        render.feed(frame, count, {"type": "recording", "id": "s"})
        take.feed(frame, count, {"type": "recording", "id": "s"})
    assert all(why != double_frames.DIMMED_HOLD for _, why in take.excused)
    assert render.hits == [] or any(why == double_frames.DIMMED_HOLD for _, why in render.excused)
