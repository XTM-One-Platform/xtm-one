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

import asyncio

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
    assert quality.QUALITY_REPORT_VERSION >= 70


# Reopened again: on the watch's 192 px grey copy a move of a fraction of its pixel and a small mix are one signal, so
# a hit is read again at the render's own size, where one sharp picture moved keeps its detail and a blend does not.

BIG_H, BIG_W = 432, 768
BIG_PAGE = gaussian_filter(np.kron(_page(32041, rows=BIG_H // 4 * 3), np.ones((4, 4))), 0.8)


def _big(down: float, push: float = 1.0, right: float = 0.0) -> np.ndarray:
    """The page at full size, scrolled *down* px, pushed about the centre and shifted *right* px."""
    yy, xx = np.mgrid[0:BIG_H, 0:BIG_W].astype(float)
    cy, cx = BIG_H / 2, BIG_W / 2
    rows = cy + (yy - cy) / push + 120 + down
    return np.asarray(map_coordinates(BIG_PAGE, [rows, cx + (xx - cx) / push + right], order=3, mode="nearest"))


def _small(picture: np.ndarray) -> np.ndarray:
    """The watch's grey copy of a full-size frame (4x box averaging)."""
    return np.asarray(picture.reshape(BIG_H // 4, 4, BIG_W // 4, 4).mean(axis=(1, 3)), dtype=np.float64)


def _confirmed(full: list[np.ndarray], repeat: int) -> tuple[list[list[float]], double_frames.DoubleWatch]:
    """*full* take frames, each shown *repeat* times (2: a 30 fps take in a 60 fps render), watched at 30 fps on
    their grey copies, then each hit read again at full size."""
    rng = np.random.default_rng(32042)
    render = [
        np.clip(p + rng.normal(0.0, 0.8, p.shape), 0, 255).astype(np.float32) for p in full for _ in range(repeat)
    ]
    fps = 30.0 * repeat
    watch = double_frames.DoubleWatch()
    for count, frame in enumerate(render[::repeat]):
        watch.feed(_small(frame), count, SCENE)
    found = [list(hit) for hit in watch.hits]

    async def read(numbers: list[int]) -> dict[int, np.ndarray]:
        return {n: render[n] for n in numbers if 0 <= n < len(render)}

    asyncio.run(double_frames.confirm(watch, read, rate=30.0, fps=fps))
    return found, watch


def _onset_full() -> list[np.ndarray]:
    """A hold, then a scroll easing in by a pixel at full size (a quarter of the grey copy's), then on."""
    return [_big(0.0)] * 6 + [_big(y) for y in (1.0, 4.5, 11.0, 20.0, 31.0)]


@pytest.mark.parametrize("repeat", [1, 2], ids=["30fps", "60fps"])
def test_a_one_pixel_scroll_onset_is_one_sharp_picture_at_full_size(repeat: int) -> None:
    _, watch = _confirmed(_onset_full(), repeat)
    assert watch.hits == []


def test_a_steady_zoom_drift_is_one_sharp_picture_at_full_size() -> None:
    _, watch = _confirmed([_big(0.0, push=1.0 + 0.0042 * k, right=0.4 * k) for k in range(12)], 1)
    assert watch.hits == []


@pytest.mark.parametrize("repeat", [1, 2], ids=["30fps", "60fps"])
@pytest.mark.parametrize("mix", [0.2, 0.5])
def test_a_true_two_picture_blend_stays_a_double_image_at_full_size(repeat: int, mix: float) -> None:
    take = [_big(0.0)] * 4 + [_big(12.0 * k) for k in range(1, 8)]
    at = 7
    take[at] = (1 - mix) * take[at - 1] + mix * take[at + 1]
    found, watch = _confirmed(take, repeat)
    assert [int(hit[0]) for hit in found] == [at]
    assert [int(hit[0]) for hit in watch.hits] == [at]
    assert not any(why == double_frames.SHARP_PICTURE for _, why in watch.excused)


def test_the_sharpness_of_a_moved_picture_and_of_a_blend() -> None:
    one, other = _big(0.0), _big(2.0)
    moved = double_frames.sharpness(one, _big(0.5), other)
    light = double_frames.sharpness(one, 0.82 * one + 0.18 * other, other)
    even = double_frames.sharpness(one, 0.5 * one + 0.5 * other, other)
    assert moved is not None and light is not None and even is not None
    assert moved >= double_frames.SHARP_ONE
    assert light < double_frames.SHARP_ONE
    assert even < 0.75


@pytest.mark.parametrize("mix", [0.2, 0.5])
def test_a_blend_of_a_sparse_picture_and_a_dense_one_is_never_one_sharp_picture(mix: float) -> None:
    """A page loading in: an almost empty picture mixed with a dense one, one neighbour carrying far more detail."""
    dense = _big(0.0)
    sparse = np.asarray(235.0 + 0.15 * (dense - 235.0))
    blend = (1 - mix) * sparse + mix * dense
    for before, after in ((sparse, dense), (dense, sparse)):
        measured = double_frames.sharpness(before, blend, after)
        assert measured is not None
        assert measured < double_frames.SHARP_ONE


def test_a_hit_whose_frames_cannot_be_read_again_stays_a_hit() -> None:
    watch = double_frames.DoubleWatch(hits=[[5, 0.5, 1.0]], around={5: (4, 6)})

    async def fails(numbers: list[int]) -> dict[int, np.ndarray]:
        raise RuntimeError("no decoder")

    async def empty(numbers: list[int]) -> dict[int, np.ndarray]:
        return {}

    assert asyncio.run(double_frames.confirm(watch, fails, rate=30.0, fps=60.0)) == 0
    assert asyncio.run(double_frames.confirm(watch, empty, rate=30.0, fps=60.0)) == 0
    assert watch.hits == [[5, 0.5, 1.0]]


def test_the_neighbours_of_a_hit_survive_a_checkpoint() -> None:
    watch = double_frames.DoubleWatch(around={5: (4, 7), 12: (10, 13)})
    other = double_frames.DoubleWatch()
    other.restore_around(watch.kept_around(10))
    assert other.around == {5: (4, 7)}


# Reopened a third time: a fresh 60 fps render relaunched across a deploy resumed its frame watch from a checkpoint an
# earlier release kept, its double images with no neighbours, so they were never read again at full size.


def _resumed(take: list[np.ndarray], repeat: int) -> double_frames.DoubleWatch:
    """*take* watched as :func:`_confirmed` does, its hits then kept by a release that kept no neighbours and
    restored into a new watch, which reads them again at full size."""
    rng = np.random.default_rng(32043)
    render = [
        np.clip(p + rng.normal(0.0, 0.8, p.shape), 0, 255).astype(np.float32) for p in take for _ in range(repeat)
    ]
    first = double_frames.DoubleWatch()
    for count, frame in enumerate(render[::repeat]):
        first.feed(_small(frame), count, SCENE)
    resumed = double_frames.DoubleWatch()
    resumed.restore(first.kept(len(take)))
    resumed.restore_around(None)

    async def read(numbers: list[int]) -> dict[int, np.ndarray]:
        return {n: render[n] for n in numbers if 0 <= n < len(render)}

    asyncio.run(double_frames.confirm(resumed, read, rate=30.0, fps=30.0 * repeat))
    return resumed


@pytest.mark.parametrize("repeat", [1, 2], ids=["30fps", "60fps"])
def test_a_scroll_onset_restored_with_no_neighbours_is_still_read_at_full_size(repeat: int) -> None:
    watch = _resumed(_onset_full(), repeat)
    assert watch.hits == []


@pytest.mark.parametrize("repeat", [1, 2], ids=["30fps", "60fps"])
def test_a_true_blend_restored_with_no_neighbours_stays_a_double_image(repeat: int) -> None:
    take = [_big(0.0)] * 4 + [_big(12.0 * k) for k in range(1, 8)]
    at = 7
    take[at] = 0.5 * take[at - 1] + 0.5 * take[at + 1]
    watch = _resumed(take, repeat)
    assert [int(hit[0]) for hit in watch.hits] == [at]


def test_a_watch_kept_by_another_version_of_the_checks_is_never_resumed(tmp_path, monkeypatch) -> None:
    from app.services.video_studio import frame_freeze

    key = frame_freeze.checkpoint_key("the drawing", fps=60, size=(1920, 1080), offset=0.0)
    assert key.endswith(f"|v{quality.QUALITY_REPORT_VERSION}")
    frame_freeze.Checkpoint(tmp_path / "frame-watch.json", key).save({"frame": 300})
    assert frame_freeze.Checkpoint(tmp_path / "frame-watch.json", key).load() == {"key": key, "frame": 300}
    monkeypatch.setattr(quality, "QUALITY_REPORT_VERSION", quality.QUALITY_REPORT_VERSION + 1)
    newer = frame_freeze.checkpoint_key("the drawing", fps=60, size=(1920, 1080), offset=0.0)
    assert frame_freeze.Checkpoint(tmp_path / "frame-watch.json", newer).load() is None


# Reopened a fourth time (v69): at a caption changeover one caption fades out while the next fades in over a held
# page. Both neighbours draw text of their own inside the caption box, so the overlay excuse, which wanted one side
# without edges of its own, was skipped; the full-size read then measured the caption band, not one sharp picture.

PILL = (slice(BIG_H - 64, BIG_H - 16), slice(BIG_W // 4, 3 * BIG_W // 4))


def _two_captions(first: float, second: float) -> np.ndarray:
    """The held page at full size with a dark caption pill burned in at the bottom, caption A's text at opacity
    *first* and caption B's, on other glyphs, at *second*."""
    out = _big(0.0)
    shown = max(first, second)
    out[PILL] = (1 - 0.7 * shown) * out[PILL] + 0.7 * shown * 20.0
    for seed, alpha in ((1, first), (2, second)):
        rng = np.random.default_rng(seed)
        text = np.zeros((BIG_H, BIG_W), dtype=bool)
        for row in (BIG_H - 56, BIG_H - 36):
            x = PILL[1].start + 8
            while x < PILL[1].stop - 12:
                width = int(rng.integers(3, 14))
                text[row : row + 10, x : x + width] = True
                x += width + int(rng.integers(3, 9))
        out[text] = (1 - alpha) * out[text] + alpha * 235.0
    return np.asarray(gaussian_filter(out, 0.6))


def _changeover() -> list[np.ndarray]:
    """A held page: caption A on screen, fading out while caption B fades in, then caption B held."""
    steps = [(1.0, 0.0), (1.0, 0.0), (0.8, 0.0), (0.55, 0.0), (0.35, 0.1), (0.15, 0.3), (0.0, 0.55), (0.0, 0.8)]
    return [_two_captions(a, b) for a, b in steps] + [_two_captions(0.0, 1.0)] * 3


def test_a_caption_changeover_is_an_overlay_on_the_grey_copy() -> None:
    rng = np.random.default_rng(32044)
    before, middle, after = (
        _encoded(_small(_two_captions(a, b)), rng, 0.5) for a, b in ((1.0, 0.0), (0.4, 0.4), (0.0, 1.0))
    )
    read = double_frames.read_blend(before, middle, after)
    assert read is not None and read.box < double_frames.OVERLAY_BOX
    assert not read.one_sided
    if read.mixed:
        assert read.excused_in_render == double_frames.OVERLAY_FADE


def test_a_box_painted_mid_fade_in_a_take_is_still_a_painted_blend() -> None:
    """The changeover excuse is the render watch's alone: a take's keyframe painted mid-fade inside a small box stays a
    blend the transition pacing drops (#10039), so :attr:`Blend.double` keeps it."""
    from tests.test_video_studio_transition_discrete_cut_10039 import _page

    before = _page(False, False).mean(axis=2)
    after = before.copy()
    after[200:260, 300:600] = 255.0
    middle = 0.5 * before + 0.5 * after
    read = double_frames.read_blend(before, middle, after)
    assert read is not None and read.box < double_frames.OVERLAY_BOX and read.share is not None
    assert read.excused is None and read.double
    assert read.excused_in_render == double_frames.OVERLAY_FADE


@pytest.mark.parametrize("repeat", [1, 2], ids=["30fps", "60fps"])
def test_a_caption_changeover_over_a_held_picture_raises_no_double_image(repeat: int) -> None:
    _, watch = _confirmed(_changeover(), repeat)
    assert watch.hits == []


@pytest.mark.parametrize("repeat", [1, 2], ids=["30fps", "60fps"])
def test_a_caption_changeover_restored_with_no_neighbours_raises_no_double_image(repeat: int) -> None:
    assert _resumed(_changeover(), repeat).hits == []


def test_a_hit_whose_neighbours_differ_inside_a_caption_box_is_excused_at_full_size() -> None:
    """The full-size read alone, on the watch-frame fallback (no neighbours kept): caption A giving way to caption B,
    the middle frame an even mix of the two, is an overlay over a held picture, not two pictures."""
    render = [_two_captions(1.0, 0.0), _two_captions(0.5, 0.5), _two_captions(0.0, 1.0)]
    watch = double_frames.DoubleWatch(hits=[[1, 0.5, 1.0]])

    async def read(numbers: list[int]) -> dict[int, np.ndarray]:
        return {n: render[n] for n in numbers if 0 <= n < len(render)}

    assert asyncio.run(double_frames.confirm(watch, read, rate=30.0, fps=30.0)) == 1
    assert watch.hits == []
    assert watch.excused == [[1, double_frames.OVERLAY_FADE]]


@pytest.mark.parametrize("repeat", [1, 2], ids=["30fps", "60fps"])
def test_a_drawn_blend_of_the_page_under_a_caption_stays_a_double_image(repeat: int) -> None:
    """A caption held over a page that steps: the page drawn as an even mix of two take frames is still two pictures."""
    take = [_big(0.0)] * 4 + [_big(12.0 * k) for k in range(1, 8)]
    for k, picture in enumerate(take):
        cap = picture.copy()
        cap[PILL] = 0.3 * cap[PILL] + 0.7 * 20.0
        take[k] = cap
    at = 7
    take[at] = 0.5 * take[at - 1] + 0.5 * take[at + 1]
    _, watch = _confirmed(take, repeat)
    assert [int(hit[0]) for hit in watch.hits] == [at]
