"""A re-judge finds a cut between two scenes of one take that differ only by the page, and never judges a placed join
as a cut (issue #3137, reopened after the production retest of #3138).

Render 8ab4f894: scenes s09-openaev-b and s09-openaev-c play the same take, only the listed page changing; the cut
changes the thumbnail by 4.3 grey levels against 8 to 15 at the other cuts, under the absolute floor, so the join was
placed 23 frames late, on a caption fading in, and that frame was judged a 51% mix of the two scenes. Fakes only.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.services.video_studio import cut_blend, encoder, render_checks

PLAN: dict[str, Any] = {
    "fps": 30,
    "frames": 360,
    "duration": 12.0,
    "scenes": [
        {"id": "s09-openaev-b", "start": 0.0, "end": 6.0, "transition_in": {"type": "cut", "duration": 0.0}},
        {"id": "s09-openaev-c", "start": 6.0, "end": 12.0, "transition_in": {"type": "cut", "duration": 0.0}},
    ],
}
MP4_FPS = 60.0
MP4_SECONDS = 12.5
#: Where the MP4 cuts (6.2 s), and where a caption pill starts fading in over the scene coming in.
REAL_CUT = 372
FADE = range(392, 412)
SIZE = (96, 54)


def _frame(index: int, size: tuple[int, int]) -> np.ndarray:
    """One take: the same window chrome on every frame, the listed page alone swapped at the cut, then a caption
    pill fading in linearly over the new page."""
    width, height = size
    picture = np.full((height, width), 30.0, dtype=np.float32)
    picture[: height // 8, :] = 90.0  # the browser chrome, the same on both scenes
    picture[:, : width // 6] = 60.0  # the side bar, the same on both scenes
    rows = range(height // 6, height - height // 6, max(1, height // 12))
    # The page: a list of rows, the second scene's rows shifted and of other lengths (a low-contrast swap).
    shift, span = (0, 0.6) if index < REAL_CUT else (2, 0.45)
    for row in rows:
        picture[row + shift : row + shift + 1, width // 5 : width // 5 + int(span * width)] = 50.0
    if index >= FADE.start:
        alpha = min(1.0, (index - FADE.start + 1) / len(FADE))
        pill = picture[height - height // 8 : height - height // 16, width // 3 : 2 * width // 3]
        pill += alpha * (140.0 - pill)
    return np.clip(picture, 0, 255).astype(np.uint8)


async def _gray_frames(
    video_path: str, *, start: float, seconds: float, fps: int, size: tuple[int, int], out_path: str
) -> list[bytes]:
    first, count = round(start * fps), round(seconds * fps)
    return [_frame(index, size).tobytes() for index in range(first, first + count)]


def test_the_page_swap_of_one_take_changes_the_thumbnail_under_the_absolute_floor() -> None:
    before, after = (_frame(i, SIZE).astype(np.float32) for i in (REAL_CUT - 1, REAL_CUT))
    change = float(np.abs(after - before).mean())
    # The premise of the issue: under the floor an ordinary cut clears, over the relative one.
    assert cut_blend.CUT_PEAK_LOW_FLOOR <= change < cut_blend.CUT_PEAK_FLOOR


def test_a_low_contrast_cut_that_is_the_one_change_of_its_window_is_read() -> None:
    assert cut_blend.cut_frame([0.01, 0.02, 0.4, 4.3, 0.01, 0.1, 0.12, 0.11, 0.02], 7900) == 7904


def test_a_low_change_among_others_of_its_size_is_never_read_as_a_cut() -> None:
    # A page scrolling a little on every frame: no change stands alone.
    assert cut_blend.cut_frame([1.0, 1.2, 0.9, 4.0, 1.1, 1.0, 1.3], 0) is None
    # Under the relative floor: encoder noise and a fade.
    assert cut_blend.cut_frame([0.01, 0.02, 2.0, 0.02, 0.01], 0) is None


def test_two_scenes_of_one_take_differing_only_by_the_page_are_cut_on_the_mp4_s_frame(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(encoder, "gray_frames", _gray_frames)
    path = str(tmp_path / "render.mp4")
    timeline = asyncio.run(cut_blend.mp4_timeline(path, PLAN, fps=MP4_FPS, seconds=MP4_SECONDS))
    assert [cut["measured"] for cut in timeline.cuts] == [pytest.approx(REAL_CUT / MP4_FPS)]
    assert timeline.placed == set()
    check = asyncio.run(cut_blend.read_cuts(path, timeline.document, size=SIZE, placed=timeline.placed))
    assert [join["frame"] for join in check.joins] == [REAL_CUT]
    # The cut itself is clean, and the caption fading in later is never read at a join.
    assert check.findings == []


def test_a_placed_join_is_never_judged_as_a_cut(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(encoder, "gray_frames", _gray_frames)
    path = str(tmp_path / "render.mp4")
    # The join placed on the caption's fade, as the retest's rejudge placed it: frames of the scene coming in alone.
    placed = cut_blend.retimed(PLAN, [(6.0, (FADE.start + 10) / MP4_FPS)], fps=MP4_FPS, seconds=MP4_SECONDS)
    unread = asyncio.run(cut_blend.read_cuts(path, placed, size=SIZE))
    # Judged as a cut, a linear fade reads as a half mix of two scenes: the false finding of the retest.
    assert [f.kind for f in unread.findings] == [render_checks.DOUBLE_IMAGE]
    check = asyncio.run(cut_blend.read_cuts(path, placed, size=SIZE, placed={"s09-openaev-c"}))
    assert check.findings == [] and check.joins == []
    assert check.skipped == [
        {"frame": FADE.start + 10, "scenes": ["s09-openaev-b", "s09-openaev-c"], "why": cut_blend.PLACED}
    ]
    assert "1 not read (placed between the cuts read" in (cut_blend.summary_line(check.as_summary()) or "")


def test_a_cut_not_found_names_its_scene_as_placed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def flat(
        video_path: str, *, start: float, seconds: float, fps: int, size: tuple[int, int], out_path: str
    ) -> list[bytes]:
        return [_frame(0, size).tobytes() for _ in range(round(seconds * fps))]

    monkeypatch.setattr(encoder, "gray_frames", flat)
    timeline = asyncio.run(cut_blend.mp4_timeline(str(tmp_path / "v.mp4"), PLAN, fps=MP4_FPS, seconds=MP4_SECONDS))
    assert timeline.placed == {"s09-openaev-c"}
