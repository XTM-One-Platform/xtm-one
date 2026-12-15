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

"""Issue #3136: a lower third fading over a drifting hold is one sharp picture, never a double image.

A held frame drifting in is the mean of its two neighbours by construction, and an overlay's fade changes its opacity
alone: ``double_frames.read_blend`` read both as a 50% mix of the frames around them. The frame keeps its neighbours'
sharpness where they differ, which a blend of two take frames never does:

* an overlay fading over a still or a drifting hold, and a drift alone, are excused with their reason;
* the quality report (the render's answer) says why;
* a true two-frame blend, inside a scroll or at a cut, is still a double image.
"""

from __future__ import annotations

import asyncio

import numpy as np
import pytest
from app.services.video_studio import (double_frames, encoder, frame_freeze,
                                       quality, render_answer)
from scipy.ndimage import gaussian_filter, map_coordinates

RATE = 30.0
H, W = 108, 192
RECORDING = {"duration": 4.0, "scenes": [{"id": "s4", "type": "recording", "start": 0.0, "end": 4.0}]}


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


PAGE, OTHER = _page(3), _page(9)


def _view(page: np.ndarray, scrolled: int) -> np.ndarray:
    return gaussian_filter(page[scrolled : scrolled + H], 0.6)


def _drifted(picture: np.ndarray, scale: float) -> np.ndarray:
    """*picture* pushed in by *scale* around its centre, as ``compositor_page.heldDrift`` draws a held frame."""
    yy, xx = np.mgrid[0:H, 0:W].astype(float)
    cy, cx = H / 2, W / 2
    return map_coordinates(picture, [cy + (yy - cy) / scale, cx + (xx - cx) / scale], order=1, mode="nearest")


def _lower_third(picture: np.ndarray, alpha: float) -> np.ndarray:
    """A dark lower third with a line of light text drawn over *picture* at opacity *alpha*."""
    out = picture.copy()
    card = (slice(80, 100), slice(10, 110))
    out[card] = (1 - alpha) * out[card] + alpha * 40.0
    text = (slice(84, 87), slice(15, 80))
    out[text] = (1 - alpha) * out[text] + alpha * 230.0
    return out


def _encoded(frame: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    return np.clip(frame + rng.normal(0.0, 1.5, frame.shape), 0, 255).astype(np.uint8)


def _fade_over_drift(total: int = 60, drift: float = 0.003) -> list[np.ndarray]:
    """A held page drifting in at *drift* a frame while a lower third fades out over its first 20 frames."""
    rng = np.random.default_rng(3136)
    held = _view(PAGE, 50)
    frames = []
    for i in range(total):
        picture = _drifted(held, 1.0 + drift * i)
        alpha = max(0.0, 1.0 - i / 20.0)
        frames.append(_encoded(_lower_third(picture, alpha) if alpha > 0 else picture, rng))
    return frames


def _watch(frames: list[np.ndarray], document: dict = RECORDING) -> frame_freeze.FrameCheck:
    async def stream(_path, *, width, height, fps, start=0.0):
        for frame in frames:
            yield frame.tobytes()

    original = encoder.iter_gray_frames
    encoder.iter_gray_frames = stream
    try:
        return asyncio.run(frame_freeze.check_frames("final.mp4", document=document, width=1920, height=1080, fps=30))
    finally:
        encoder.iter_gray_frames = original


def test_an_overlay_fading_over_a_still_hold_is_excused_as_an_overlay_fade():
    rng = np.random.default_rng(1)
    held = _view(PAGE, 50)
    read = double_frames.read_blend(*(_encoded(_lower_third(held, a), rng) for a in (0.6, 0.5, 0.4)))
    assert read is not None and not read.double and not read.one_sided
    assert read.excused == double_frames.OVERLAY_FADE


def test_an_overlay_fading_over_a_drifting_hold_is_never_a_double_image():
    rng = np.random.default_rng(2)
    held = _view(PAGE, 50)
    frames = [_encoded(_lower_third(_drifted(held, 1.0 + 0.003 * k), 0.6 - 0.1 * k), rng) for k in range(3)]
    read = double_frames.read_blend(*frames)
    assert read is not None and not read.double and not read.one_sided
    assert read.excused is not None


@pytest.mark.parametrize("drift", [0.001, 0.003, 0.006, 0.01])
def test_a_drifting_hold_is_one_sharp_picture(drift):
    rng = np.random.default_rng(3)
    held = _view(PAGE, 50)
    read = double_frames.read_blend(*(_encoded(_drifted(held, 1.0 + drift * k), rng) for k in range(3)))
    assert read is None or (not read.double and not read.one_sided)
    if read is not None and read.mixed:
        assert read.excused == double_frames.DRIFTING_HOLD


@pytest.mark.parametrize("mix", [0.3, 0.5, 0.7])
@pytest.mark.parametrize("step", [3, 6])
def test_a_blend_of_two_take_frames_is_still_a_double_image(mix, step):
    rng = np.random.default_rng(4)
    one, other = _view(PAGE, 40), _view(PAGE, 40 + step)
    read = double_frames.read_blend(
        _encoded(one, rng), _encoded((1 - mix) * one + mix * other, rng), _encoded(other, rng)
    )
    assert read is not None and read.excused is None and read.double


def test_a_small_scroll_step_blended_is_never_excused():
    rng = np.random.default_rng(4)
    one, other = _view(PAGE, 40), _view(PAGE, 42)
    read = double_frames.read_blend(_encoded(one, rng), _encoded(0.5 * one + 0.5 * other, rng), _encoded(other, rng))
    assert read is not None and read.mixed and read.excused is None


@pytest.mark.parametrize("alpha_step", [0.1, 0.3, 0.45])
def test_a_fast_overlay_fade_is_excused_too(alpha_step):
    rng = np.random.default_rng(6)
    held = _view(PAGE, 50)
    read = double_frames.read_blend(*(_encoded(_lower_third(held, 0.95 - alpha_step * k), rng) for k in range(3)))
    assert read is not None and not read.double and not read.one_sided
    assert read.excused == double_frames.OVERLAY_FADE


@pytest.mark.parametrize("mix", [0.3, 0.5])
def test_a_blend_at_a_cut_is_still_a_double_image(mix):
    rng = np.random.default_rng(5)
    one, other = _view(PAGE, 50), _view(OTHER, 0)
    read = double_frames.read_blend(
        _encoded(one, rng), _encoded((1 - mix) * one + mix * other, rng), _encoded(other, rng)
    )
    assert read is not None and read.excused is None and read.double


@pytest.mark.parametrize("mix", [1 / 3, 0.5])
def test_a_sideways_step_of_a_sparse_page_is_still_a_double_image(mix):
    """A few bars stepping 6 px sideways change under :data:`double_frames.OVERLAY_AREA` of the frame with their
    edges half alike: both neighbours keep edges of their own, so the mix is two pictures, never an overlay fade."""
    one = np.zeros((60, 108))
    other = np.zeros((60, 108))
    for row in range(5, 55, 10):
        one[row : row + 3, 10:90] = 255.0
        other[row : row + 3, 16:96] = 255.0
    read = double_frames.read_blend(one, (1 - mix) * one + mix * other, other)
    assert read is not None and read.area < double_frames.OVERLAY_AREA
    assert read.excused is None and read.double


def test_the_render_watch_finds_no_double_image_and_says_why_it_excused_the_fade():
    check = _watch(_fade_over_drift())
    assert [f for f in check.findings if f.kind == "double_image"] == []
    excused = check.summary.get("double_images_excused") or []
    assert excused and all(item["scene"] == "s4" for item in excused)
    assert {item["because"] for item in excused} <= {double_frames.OVERLAY_FADE, double_frames.DRIFTING_HOLD}


def test_the_answer_lists_the_excused_frames_with_their_reason():
    frames = {
        "double_images_excused": [
            {"scene": "s4", "at": 0.1, "end": 0.6, "frames": 15, "because": double_frames.OVERLAY_FADE}
        ]
    }
    answer = render_answer.of_checks({"frames": frames, "findings": []})
    (spared,) = [item for item in answer.by_design if "double image" in item["what"]]
    assert spared["scene"] == "s4" and spared["because"] == double_frames.OVERLAY_FADE
    assert "15 frame(s)" in spared["what"] and "0:00.10 to 0:00.60" in spared["what"]
    assert answer.findings == []


def test_a_resumed_watch_keeps_the_frames_it_excused():
    watch, holds, doubles = frame_freeze.FreezeWatch(RATE), frame_freeze.DesignedHolds(), double_frames.DoubleWatch()
    doubles.excused = [[5, double_frames.OVERLAY_FADE], [40, double_frames.DRIFTING_HOLD]]
    watch.restore(30, [], {})
    kept = frame_freeze._kept_state(watch, holds, [], [], doubles)
    assert kept["doubles_excused"] == [[5, double_frames.OVERLAY_FADE]]
    again = double_frames.DoubleWatch()
    frame_freeze._restore(kept, frame_freeze.FreezeWatch(RATE), frame_freeze.DesignedHolds(), [], [], again)
    assert again.excused == [[5, double_frames.OVERLAY_FADE]]


@pytest.mark.parametrize("drift", [0.006, 0.01, 0.015, 0.02])
def test_a_lower_third_fading_over_a_faster_drift_raises_no_double_image(drift):
    """#3136 reopened: past a pixel of push both neighbours draw edges of their own, and the hold still read as a
    50% mix: every frame of the hold is excused, none is a finding."""
    check = _watch(_fade_over_drift(drift=drift))
    assert [f for f in check.findings if f.kind == "double_image"] == []
    assert check.summary.get("double_images_excused")


@pytest.mark.parametrize("drift", [0.015, 0.02])
def test_a_drift_with_edges_on_both_sides_is_excused_as_a_drifting_hold(drift):
    rng = np.random.default_rng(7)
    held = _view(PAGE, 50)
    read = double_frames.read_blend(*(_encoded(_drifted(held, 1.0 + drift * k), rng) for k in range(3)))
    assert read is None or not read.double
    if read is not None and read.mixed:
        assert read.excused == double_frames.DRIFTING_HOLD


def test_a_hit_inside_its_excused_span_is_no_finding():
    """The strongest blend of a drift + fading overlay sequence sits inside the span the watch excused: no finding."""
    excused = [[k, double_frames.OVERLAY_FADE] for k in range(150, 160) if k != 155]
    assert double_frames.findings([[155, 0.496, 1.0]], RATE, RECORDING, excused=excused) == []
    # Two hits side by side inside the span: one run, still none.
    excused = [[k, double_frames.OVERLAY_FADE] for k in range(150, 160) if k not in (154, 155)]
    assert double_frames.findings([[154, 0.5, 1.0], [155, 0.496, 1.0]], RATE, RECORDING, excused=excused) == []


def test_a_hit_at_the_edge_of_an_excused_span_is_still_a_finding():
    """A true blend at a cut that follows an excused hold has excused frames on one side only: still flagged."""
    excused = [[k, double_frames.DRIFTING_HOLD] for k in range(140, 155)]
    (found,) = double_frames.findings([[155, 0.5, 1.0]], RATE, RECORDING, excused=excused)
    assert found.data["frame"] == 155


def test_a_previews_finding_names_the_document_frame_and_the_mp4_second():
    """The frame number counts from the document's start (the preview's offset included), its time from the MP4's."""
    document = {"duration": 20.0, "fps": 30, "scenes": [{"id": "s4", "type": "recording", "start": 0.0, "end": 20.0}]}
    (found,) = double_frames.findings([[163, 0.5, 1.0]], RATE, document, offset=4.6)
    assert found.data["frame"] == 138 + 163 and found.data["frame_at"] == pytest.approx(163 / RATE, abs=1e-3)


def test_the_quality_report_version_is_bumped():
    assert quality.QUALITY_REPORT_VERSION >= 65
