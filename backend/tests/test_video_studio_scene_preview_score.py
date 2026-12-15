"""A scene preview of a video that plays a score of music cues. A synthetic 12-scene video, synthetic ids.

* the window's spec is valid: it names only the cues whose scene it holds,
  the cue playing where it starts re-anchored on its first scene;
* the window plays the same cue at the same offset into its track as the
  whole video does at that time, at every cue boundary;
* a video with a single source previews as before.
"""

from __future__ import annotations

import pytest
from app.services.video_studio import music as music_tracks
from app.services.video_studio import render, timeline
from app.services.video_studio.spec import (parse_video_spec,
                                            validate_video_spec)

#: Ten cues over twelve scenes: s0 s2 s3 s4 s5 s6 s8 s9 s10 s11 start one.
CUE_SCENES = ["s0", "s2", "s3", "s4", "s5", "s6", "s8", "s9", "s10", "s11"]


def _music_id(index: int) -> str:
    return f"00000000-0000-0000-0000-{index:012d}"


def _scored(**music) -> dict:
    return validate_video_spec(
        {
            "title": "Synthetic score",
            "freestyle": True,
            "fade_in": False,
            "fade_out": False,
            "scenes": [
                {"id": f"s{i}", "type": "statement", "lines": [f"Line {i}"], "duration": 3 + i % 3} for i in range(12)
            ],
            "music": {
                "cues": [
                    {"from_scene": scene, "music_id": _music_id(i + 1), "start": 1.5 * i, "crossfade_s": 0}
                    for i, scene in enumerate(CUE_SCENES)
                ],
                **music,
            },
        }
    )


def _starts(document: dict) -> dict[str, float]:
    return {str(s["id"]): float(s["start"]) for s in document["scenes"]}


def _heard(spec: dict, document: dict, at: float) -> tuple[str, float]:
    """``(track, seconds into it)`` the score of *spec*, planned as *document*, plays at *at* seconds."""
    score = music_tracks.ScoreBed.of(parse_video_spec(spec).music, float(document["duration"]), _starts(document))
    assert score is not None
    cue = [c for c in score.cues if c.at <= at + 1e-6][-1]
    return cue.ref, cue.start + (at - cue.at)


@pytest.mark.parametrize("target", [f"s{i}" for i in range(12)])
def test_every_scene_of_a_scored_video_previews_the_bars_the_whole_video_plays(target):
    effective = _scored()
    full = timeline.estimate_plan(parse_video_spec(effective), {}).document
    window, index = render.scene_window(effective, target, full)
    # The window's spec parses: no cue names a scene it does not hold.
    parsed = parse_video_spec(window)
    held = {scene.id for scene in parsed.scenes}
    assert {cue.from_scene for cue in parsed.music.cues} <= held
    assert window["scenes"][index]["id"] == target
    document = timeline.estimate_plan(parsed, {}).document
    origin = _starts(full)[window["scenes"][0]["id"]]
    # Each scene of the window hears, at its start and halfway through, what the whole video plays there.
    for scene in document["scenes"]:
        for at in (float(scene["start"]), float(scene["start"]) + 1.0):
            track, offset = _heard(window, document, at)
            whole_track, whole_offset = _heard(effective, full, origin + at)
            assert track == whole_track
            assert offset == pytest.approx(whole_offset, abs=0.05)


def test_the_cue_playing_where_the_window_opens_is_re_anchored_and_starts_in_place():
    effective = _scored()
    full = timeline.estimate_plan(parse_video_spec(effective), {}).document
    # s8 straddles nothing: its window s7 s8 s9 opens inside the cue of s6 and holds the cues of s8 and s9.
    window, _ = render.scene_window(effective, "s8", full)
    cues = window["music"]["cues"]
    assert [c["from_scene"] for c in cues] == ["s7", "s8", "s9"]
    assert cues[0]["music_id"] == _music_id(6)
    starts = _starts(full)
    assert cues[0]["start"] == pytest.approx(1.5 * 5 + starts["s7"] - starts["s6"])
    assert cues[0]["fade_in"] == 0.0
    # The cues inside the window are as written.
    assert cues[1]["start"] == pytest.approx(1.5 * 6) and cues[2]["start"] == pytest.approx(1.5 * 7)


def test_a_window_opening_on_a_cue_scene_starts_that_cue_from_its_own_start():
    effective = _scored()
    full = timeline.estimate_plan(parse_video_spec(effective), {}).document
    window, _ = render.scene_window(effective, "s3", full)
    cues = window["music"]["cues"]
    assert [c["from_scene"] for c in cues] == ["s2", "s3", "s4"]
    assert cues[0]["start"] == pytest.approx(1.5 * 1)


def test_the_first_scene_keeps_the_first_cue_and_its_fade_in():
    effective = _scored()
    full = timeline.estimate_plan(parse_video_spec(effective), {}).document
    window, _ = render.scene_window(effective, "s0", full)
    cues = window["music"]["cues"]
    assert [c["from_scene"] for c in cues] == ["s0"]
    assert cues[0]["start"] == 0.0 and cues[0]["fade_in"] == 1.0


def test_a_single_source_video_previews_as_before():
    effective = validate_video_spec(
        {
            "title": "Single",
            "freestyle": True,
            "scenes": [{"id": f"s{i}", "type": "statement", "lines": [f"L{i}"], "duration": 4} for i in range(5)],
            "music": {"music_id": _music_id(1), "start": 2.0},
        }
    )
    full = timeline.estimate_plan(parse_video_spec(effective), {}).document
    window, _ = render.scene_window(effective, "s2", full)
    assert "cues" not in window["music"] or not window["music"]["cues"]
    assert window["music"]["start"] == pytest.approx(2.0 + _starts(full)["s1"])
