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

"""Issue #3105: a double image a render left open is re-judged by the scene's newer preview on its own frames.

Clean frames close it; a preview that finds it again holds it, with its time and its cause (the source take or the
drawing path); the gate says which render or preview holds each open one.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
from scipy.ndimage import gaussian_filter

from app.services.video_studio import double_frames, double_take, render_checks

RATE = 30.0
H, W = 108, 192
RENDERED = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)
SCENE = {
    "id": "s10-xtmone",
    "type": "recording",
    "start": 0.0,
    "end": 4.0,
    "src_fps": 30.0,
    "src_frames": 120,
    "src_w": 1920,
    "src_h": 1080,
}
DOCUMENT = {"duration": 4.0, "scenes": [SCENE]}


def _page(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    page = np.full((H * 2, W), 235.0)
    for y in range(4, H * 2 - 6, 9):
        x = 4
        while x < W - 10:
            width = int(rng.integers(4, 18))
            page[y : y + 3, x : x + width] = 60
            x += width + int(rng.integers(3, 6))
    return page


PAGE = _page(3)


def _frames(double_at: int | None = None) -> dict[int, np.ndarray]:
    """Take frames scrolling a page 3 px a frame; *double_at*: a 50/50 mix of the two around it."""
    frames = {i: gaussian_filter(PAGE[3 * i : 3 * i + H], 0.6) for i in range(30)}
    if double_at is not None:
        frames[double_at] = 0.5 * frames[double_at - 1] + 0.5 * frames[double_at + 1]
    return frames


def _double(at: float = 0.5, **data) -> render_checks.Finding:
    return (
        double_frames.findings([[int(at * RATE), 0.5, 1.0]], RATE, DOCUMENT)[0]
        if not data
        else render_checks.Finding(
            render_checks.DOUBLE_IMAGE,
            at,
            at + 1 / RATE,
            SCENE["id"],
            "1 frame draws two pictures",
            render_checks.WARN,
            data,
        )
    )


def _checks(*findings: render_checks.Finding) -> dict:
    return render_checks.Checks(findings=list(findings)).as_dict()


def _drawing(previews: dict) -> dict:
    return previews[SCENE["id"]]["drawings"][0]


# ── What a preview records ────────────────────────────────────────────────


def test_a_clean_preview_records_that_it_judged_no_double_image():
    previews = render_checks.record_seen(None, {SCENE["id"]: "d1"}, "p1", checks=_checks(), stage="preview")
    assert _drawing(previews)[render_checks.DOUBLE_IMAGES] == []


def test_a_preview_that_finds_one_records_its_time_and_cause():
    finding = _double(1.2, cause="drawing", frame_at=1.2)
    previews = render_checks.record_seen(None, {SCENE["id"]: "d1"}, "p1", checks=_checks(finding), stage="preview")
    assert _drawing(previews)[render_checks.DOUBLE_IMAGES] == [
        {"at": 1.2, "end": round(1.2 + 1 / RATE, 3), "cause": "drawing"}
    ]


def test_a_drawing_with_no_checks_records_nothing_it_did_not_judge():
    previews = render_checks.record_seen(None, {SCENE["id"]: "d1"}, "p1")
    assert render_checks.DOUBLE_IMAGES not in _drawing(previews)


# ── Re-judged by the newer drawing ────────────────────────────────────────


def _newer(found: list[dict] | None, *, render_id: str = "p-new", after: timedelta = timedelta(minutes=5)) -> dict:
    drawing = {"render_id": render_id, "at": (RENDERED + after).isoformat(), "stage": "preview"}
    if found is not None:
        drawing[render_checks.DOUBLE_IMAGES] = found
    return drawing


HELD = _double(1.0).as_dict()


def test_a_newer_clean_preview_closes_the_render_s_double_image():
    assert render_checks.rejudged(_newer([]), "r-old", RENDERED, HELD) == []


def test_a_newer_preview_that_finds_it_again_holds_it():
    again = [{"at": 1.0, "end": 1.033, "cause": "source_take"}]
    assert render_checks.rejudged(_newer(again), "r-old", RENDERED, HELD) == again


def test_a_drawing_older_than_the_render_re_judges_nothing():
    assert render_checks.rejudged(_newer([], after=timedelta(minutes=-5)), "r-old", RENDERED, HELD) is None


def test_the_render_s_own_drawing_re_judges_nothing():
    assert render_checks.rejudged(_newer([], render_id="r-old"), "r-old", RENDERED, HELD) is None


def test_a_drawing_recorded_before_the_fix_re_judges_nothing():
    assert render_checks.rejudged(_newer(None), "r-old", RENDERED, HELD) is None


def test_another_held_kind_is_never_closed_this_way():
    frozen = {**HELD, "kind": render_checks.FROZEN}
    assert render_checks.rejudged(_newer([]), "r-old", RENDERED, frozen) is None


def test_a_naive_render_time_is_read_as_utc():
    assert render_checks.rejudged(_newer([]), "r-old", RENDERED.replace(tzinfo=None), HELD) == []


# ── Who holds it, as the gate says it ─────────────────────────────────────


def test_an_open_finding_names_the_render_that_holds_it():
    assert render_checks.holder_words("8ab4f894-0000", None, None) == "held by render `8ab4f894`"


def test_a_re_reported_finding_names_the_preview_its_time_and_cause():
    drawing = _newer(None, render_id="30cfafa0-1111")
    words = render_checks.holder_words("8ab4f894", drawing, [{"at": 75.9, "end": 75.93, "cause": "drawing"}])
    assert words.startswith("re-reported by preview `30cfafa0` at 1:15.90")
    assert "drawing path" in words


# ── The cause: the source take or the drawing path ────────────────────────


def test_a_blended_take_frame_is_the_source_take_s():
    assert double_take.cause_of(_frames(double_at=15), 15) == "source_take"


def test_a_clean_take_frame_puts_it_on_the_drawing_path():
    assert double_take.cause_of(_frames(), 15) == "drawing"


def test_a_take_frame_not_read_has_no_cause():
    assert double_take.cause_of({15: _frames()[15]}, 15) is None


def test_the_take_frame_follows_the_scene_s_time_map():
    scene = {**SCENE, "start": 2.0, "time_map": [[0.0, 0.0], [2.0, 1.0]]}
    assert double_take.take_frame_at(scene, 3.0) == 15
    assert double_take.take_frame_at(SCENE, 0.5) == 15


def _attributed(
    finding: render_checks.Finding, frames: dict[int, np.ndarray], offset: float = 0.0
) -> render_checks.Finding:
    async def read(_path, wanted, *, src_fps, size):
        return {frame: frames[frame] for frame in wanted if frame in frames}

    sources = {f"take/{SCENE['id']}": SimpleNamespace(path="take.mp4", fps=30.0)}
    return asyncio.run(double_take.attribute_causes([finding], DOCUMENT, sources=sources, offset=offset, read=read))[0]


def test_a_render_s_double_image_is_said_with_the_source_take_cause():
    found = _attributed(_double(0.5), _frames(double_at=15))
    assert found.data["cause"] == "source_take" and found.data["take_frame"] == 15
    assert "cause: the source take" in found.message


def test_a_render_s_double_image_over_a_clean_take_is_the_drawing_path_s():
    found = _attributed(_double(0.5), _frames())
    assert found.data["cause"] == "drawing" and "cause: the drawing path" in found.message


def test_a_double_image_read_on_the_take_itself_is_the_source_take_s():
    finding = _double(0.5, frame_at=0.5, take_frame=15)
    assert _attributed(finding, {}).data["cause"] == "source_take"


def test_a_take_that_cannot_be_read_leaves_the_finding_as_it_was():
    finding = _double(0.5)
    assert _attributed(finding, {}) == finding


def test_other_findings_are_left_alone():
    frozen = render_checks.Finding(render_checks.FROZEN, 0.5, 1.0, SCENE["id"], "frozen", render_checks.WARN)
    assert _attributed(frozen, _frames()) == frozen
