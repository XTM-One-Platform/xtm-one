"""A re-judged render reads its cut joins where its MP4 cuts, never where the plan saved since puts them (issue #3137).

* :func:`cut_blend.mp4_timeline` finds each planned cut on the MP4's own frames and moves the plan onto them, so every
  join of the cuts table lies on the frame the MP4 cuts at, counted at the MP4's frame rate;
* a finding between a plan join and the real cut is attributed to the scene the MP4 still shows;
* a gradual change (a crossfade) is never read as a cut. Fakes only: no ffmpeg.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from app.services.video_studio import (cut_blend, encoder, render_checks,
                                       render_rejudge)

PLAN: dict[str, Any] = {
    "fps": 30,
    "frames": 360,
    "duration": 12.0,
    "scenes": [
        {"id": "s01", "start": 0.0, "end": 4.0, "transition_in": {"type": "cut", "duration": 0.0}},
        {"id": "s02", "start": 4.0, "end": 8.0, "transition_in": {"type": "cut", "duration": 0.0}},
        {"id": "s03", "start": 8.0, "end": 12.0, "transition_in": {"type": "cut", "duration": 0.0}},
    ],
}
MP4_FPS = 60.0
MP4_SECONDS = 13.0
#: Where the MP4 really cuts: 0.70 s and 1.00 s after the plan's joins, as the issue measured.
REAL_CUTS = (282, 540)


def _picture(seed: int, size: tuple[int, int]) -> np.ndarray:
    rng = np.random.default_rng(seed)
    picture = np.full((size[1], size[0]), 40, dtype=np.uint8)
    for _ in range(10):
        x, y = int(rng.integers(0, size[0] // 2)), int(rng.integers(0, size[1] // 2))
        picture[y : y + size[1] // 3, x : x + size[0] // 3] = int(rng.integers(150, 250))
    return picture


def _fake_mp4(asked: list[tuple[int, int, int]]) -> Callable[..., Awaitable[list[bytes]]]:
    async def gray_frames(
        video_path: str, *, start: float, seconds: float, fps: int, size: tuple[int, int], out_path: str
    ) -> list[bytes]:
        first, count = round(start * fps), round(seconds * fps)
        asked.append((first, count, fps))
        frames = range(first, first + count)
        return [_picture(sum(frame >= cut for cut in REAL_CUTS), size).tobytes() for frame in frames]

    return gray_frames


def test_the_cut_is_the_frame_after_the_change_that_stands_out() -> None:
    assert cut_blend.cut_frame([1.0, 1.2, 0.9, 40.0, 1.1, 1.0], 100) == 104


def test_a_gradual_change_is_never_read_as_a_cut() -> None:
    # A crossfade changes the picture a little on every frame: no change stands out.
    assert cut_blend.cut_frame([8.0, 8.2, 7.9, 8.1, 8.0, 8.3], 0) is None
    assert cut_blend.cut_frame([0.5, 0.4, 2.0, 0.5], 0) is None


def test_the_plan_is_moved_onto_the_cuts_the_mp4_plays() -> None:
    document = cut_blend.retimed(PLAN, [(4.0, 4.7), (8.0, 9.0)], fps=MP4_FPS, seconds=MP4_SECONDS)
    assert [(s["start"], s["end"]) for s in document["scenes"]] == [(0.0, 4.7), (4.7, 9.0), (9.0, 13.0)]
    assert document["fps"] == MP4_FPS and document["frames"] == 780 and document["duration"] == MP4_SECONDS
    # The plan itself is left as it was.
    assert PLAN["scenes"][1]["start"] == 4.0


def test_a_cut_found_out_of_order_never_runs_the_timeline_backwards() -> None:
    document = cut_blend.retimed(PLAN, [(4.0, 9.5), (8.0, 9.0)], fps=MP4_FPS, seconds=MP4_SECONDS)
    starts = [s["start"] for s in document["scenes"]]
    assert starts == sorted(starts)


def test_every_join_of_the_cuts_table_lies_on_the_mp4_s_cut_at_its_frame_rate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: list[tuple[int, int, int]] = []
    monkeypatch.setattr(encoder, "gray_frames", _fake_mp4(asked))
    path = str(tmp_path / "render.mp4")
    timeline = asyncio.run(cut_blend.mp4_timeline(path, PLAN, fps=MP4_FPS, seconds=MP4_SECONDS))
    assert [cut["measured"] for cut in timeline.cuts] == [pytest.approx(4.7), pytest.approx(9.0)]
    assert all(fps == 60 for _first, _count, fps in asked)
    check = asyncio.run(cut_blend.read_cuts(path, timeline.document, size=(64, 36)))
    summary = check.as_summary(read_on="stored MP4, re-judged")
    assert summary["fps"] == MP4_FPS
    assert [join["frame"] for join in summary["joins"]] == list(REAL_CUTS)
    # Each join read on frames of one scene each side: the true cut draws no frame of two scenes.
    assert check.findings == []
    note = timeline.note(12.0, MP4_SECONDS)
    assert "2 of 2 cut(s) read on the MP4's frames at 60 fps" in note and "largest move 1.00 s" in note


def test_a_cut_with_no_change_standing_out_is_placed_between_the_cuts_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def flat(
        video_path: str, *, start: float, seconds: float, fps: int, size: tuple[int, int], out_path: str
    ) -> list[bytes]:
        return [_picture(1, size).tobytes() for _ in range(round(seconds * fps))]

    monkeypatch.setattr(encoder, "gray_frames", flat)
    timeline = asyncio.run(cut_blend.mp4_timeline(str(tmp_path / "v.mp4"), PLAN, fps=MP4_FPS, seconds=MP4_SECONDS))
    assert [cut["measured"] for cut in timeline.cuts] == [None, None]
    # Stretched onto the MP4's length, never left on the plan's.
    assert timeline.document["scenes"][-1]["end"] == MP4_SECONDS
    assert "2 placed between the cuts read" in timeline.note(12.0, MP4_SECONDS)


def test_a_finding_between_the_plan_join_and_the_real_cut_is_the_scene_the_mp4_shows() -> None:
    document = cut_blend.retimed(PLAN, [(4.0, 4.7), (8.0, 9.0)], fps=MP4_FPS, seconds=MP4_SECONDS)
    finding = render_checks.Finding(
        "double_image", 4.4, 4.42, "s02", "two pictures", render_checks.WARN, {"frame_at": 4.4}
    )
    found = render_rejudge._attributed(render_rejudge._framed([finding], MP4_FPS), document, MP4_FPS)
    assert found[0].scene_id == "s01"
    # Its frame counted at the MP4's rate: round(4.4 x 60).
    assert found[0].data["frame"] == 264


def test_the_mp4_s_own_rate_is_read_and_the_render_s_record_stands_when_it_cannot_be(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def probe(path: str) -> encoder.MediaInfo:
        return encoder.MediaInfo(13.0, 1920, 1080, 60.0, 780, True, True)

    monkeypatch.setattr(encoder, "probe", probe)
    assert asyncio.run(render_rejudge._mp4_rate("x.mp4", 30.0, 12.0)) == (60.0, 13.0)

    async def broken(path: str) -> encoder.MediaInfo:
        raise encoder.EncoderError("ffprobe exited 1")

    monkeypatch.setattr(encoder, "probe", broken)
    assert asyncio.run(render_rejudge._mp4_rate("x.mp4", 30.0, 12.0)) == (30.0, 12.0)
