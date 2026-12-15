"""A re-judged finding is attributed to the scene that plays at its time (issue #3108). Fakes only.

* the frozen-picture watch reading a document planned at one rate (an estimate's 30 fps) at the MP4's own (24 fps)
  counts its frames again from the document's length, so a frame past the 30 fps count is no longer read as the
  last scene's;
* the re-judge moves a finding whose scene does not play at its time to the one that does, and names no scene for a
  finding past every scene's end - never the last scene seen.
"""

from __future__ import annotations

from typing import Any

from app.services.video_studio import (frame_freeze, render_checks,
                                       render_rejudge)

SPANS = {"s01": (0.0, 4.0), "s02": (4.0, 8.0), "s03": (8.0, 12.0)}
DOCUMENT: dict[str, Any] = {
    "fps": 30,
    "duration": 12.0,
    "frames": 360,
    "scenes": [
        {"id": "s01", "start": 0.0, "end": 4.0},
        {"id": "s02", "start": 4.0, "end": 8.0},
        {"id": "s03", "start": 8.0, "end": 12.0},
    ],
}


def test_a_60_fps_mp4_judged_on_a_30_fps_plan_reads_its_second_half_on_the_right_scene() -> None:
    # The case of the issue: the plan's 360 frames at 30 fps read as 6 s at 60 fps, every later frame clamped to
    # the scene at 6 s. Counted again at 60 fps, the watch's frame 300 (frame 600 of the MP4, 10 s) is s03's.
    shown = frame_freeze.Shown.of(DOCUMENT, 60, frame_freeze.analysis_rate(60))
    assert shown.owners.total == 720 and shown.step == 2
    assert shown.scene(300)["id"] == "s03"
    assert shown.scene(150)["id"] == "s02"


def test_the_watch_at_another_rate_counts_the_document_s_frames_again() -> None:
    # Planned at 30 fps (360 frames), watched at 24: frame 200 of the MP4 is 8.33 s, in s03.
    shown = frame_freeze.Shown.of(DOCUMENT, 24, frame_freeze.analysis_rate(24))
    assert shown.owners.total == 288
    assert shown.scene(200)["id"] == "s03"
    assert shown.scene(100)["id"] == "s02"
    assert shown.scene(10)["id"] == "s01"


def test_the_watch_at_the_document_s_rate_keeps_its_frame_count() -> None:
    shown = frame_freeze.Shown.of(DOCUMENT, 30, frame_freeze.analysis_rate(30))
    assert shown.owners.total == 360 and shown.scene(250)["id"] == "s03"


def _finding(at: float, end: float, scene_id: str | None, **data: float) -> render_checks.Finding:
    return render_checks.Finding("double_image", at, end, scene_id, "two pictures", render_checks.WARN, data)


def test_a_finding_on_a_scene_that_ended_is_moved_to_the_scene_playing_at_its_time() -> None:
    found = render_rejudge._attributed([_finding(9.0, 9.5, "s01", frame_at=9.2)], DOCUMENT, 30.0)
    assert found[0].scene_id == "s03" and "outside_scenes" not in found[0].data


def test_a_finding_within_its_scene_is_kept_as_it_is() -> None:
    finding = _finding(5.0, 5.5, "s02", frame_at=5.2)
    assert render_rejudge._attributed([finding], DOCUMENT, 30.0) == [finding]


def test_a_finding_past_every_scene_names_no_scene() -> None:
    found = render_rejudge._attributed([_finding(14.0, 15.0, "s03", minimum_at=14.5)], DOCUMENT, 30.0)
    assert found[0].scene_id is None and found[0].data["outside_scenes"] is True


def test_a_finding_without_a_second_of_its_own_is_read_at_the_middle_of_its_stretch() -> None:
    found = render_rejudge._attributed([_finding(7.0, 9.0, "s01")], DOCUMENT, 30.0)
    assert found[0].scene_id == "s03"


def test_every_rejudged_finding_lies_within_its_scene() -> None:
    findings = [
        _finding(1.0, 1.2, "s03", frame_at=1.1),
        _finding(6.0, 6.2, "s01", frame_at=6.1),
        _finding(11.0, 11.2, "s02", frame_at=11.1),
    ]
    for finding in render_rejudge._attributed(findings, DOCUMENT, 30.0):
        start, end = SPANS[str(finding.scene_id)]
        assert start <= finding.data["frame_at"] <= end
