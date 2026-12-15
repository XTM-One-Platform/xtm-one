"""A narration cue that overruns over a still picture holds that picture, never lands late (#3390, scope 6)."""

from __future__ import annotations

import functools
from types import SimpleNamespace

from app.services.video_studio import narration_cues
from app.services.video_studio.timeline import (hold_at, map_inverse,
                                                still_before_step)

# A take: a click at 1-1.5 s, nothing until step 2 (a click shown at 6 s), then step 3 at 8 s.
EVENTS = [
    {"step": 1, "action": "click", "t0": 1.0, "t1": 1.5, "ta": 1.0},
    {"step": 2, "action": "click", "t0": 6.0, "t1": 6.4, "ta": 6.0},
    {"step": 3, "action": "click", "t0": 8.0, "t1": 8.3, "ta": 8.0},
]
MAP = [(0.0, 0.0), (10.0, 10.0)]


def test_the_frame_before_a_step_on_a_still_picture_is_the_hold_point():
    # Step 2's motion starts ACTIVE_BEFORE (0.3 s) before its click; nothing moves between 2.4 and 5.7 s.
    assert still_before_step(EVENTS, 2, floor=0.0) == 5.7


def test_a_step_motion_runs_into_is_not_a_still_picture():
    busy = [*EVENTS, {"step": 9, "action": "scroll", "t0": 4.0, "t1": 6.5, "ta": 4.0}]
    assert still_before_step(busy, 2, floor=0.0) is None


def test_a_step_absent_or_at_the_trim_is_not_held():
    assert still_before_step(EVENTS, 7, floor=0.0) is None
    assert still_before_step(EVENTS, 2, floor=5.9) is None


def test_the_hold_is_held_frames_and_shifts_what_follows():
    held = hold_at(MAP, 5.7, 2.0)
    assert held == [(0.0, 0.0), (5.7, 5.7), (7.7, 5.7), (12.0, 10.0)]
    # Footage before and after plays at its own speed: only the held stretch keeps one recording frame.
    assert map_inverse(held, 8.0) == 10.0
    assert hold_at(MAP, 5.7, 0.0) == MAP


def test_the_plan_holds_the_still_so_a_long_cue_does_not_push_the_next_one_late():
    """Acceptance: a cue that overruns into the next step's cue holds the still picture before that step, so the next
    cue lands on its step; the save check reports no overrun."""
    from app.services.video_studio import timeline
    from app.services.video_studio.spec import parse_video_spec

    take_id = "0f3c4a55-8a5b-4d2e-9a3a-2b1b4c5d6e7f"
    events = [
        {"step": 0, "action": "click", "label": "Overview", "t0": 3.5, "ta": 4.0, "t1": 4.3, "ok": True},
        {"step": 1, "action": "click", "label": "Alerts", "t0": 9.5, "ta": 10.0, "t1": 10.3, "ok": True},
    ]
    long = "This sentence keeps on going far past the moment the next page opens on screen " * 2
    spec = parse_video_spec(
        {
            "title": "Hold",
            "voiceover": {"enabled": False},
            "scenes": [
                {
                    "id": "rec",
                    "type": "recording",
                    "take_id": take_id,
                    "idle": {"mode": "off"},
                    "narration_cues": [{"text": long.strip(), "at_step": 0}, {"text": "Alerts gather.", "at_step": 1}],
                }
            ],
        }
    )
    take = timeline.TakeMedia(take_id, 20.0, 1600, 900, 1.0, 30, 600, events=events)
    plan = timeline.plan(spec, timeline.PlanMedia(takes={take_id: take}, voices={}), fps=30, theme={"logo": None})
    placed = plan.narration_cues["rec"]
    steps = {w.step: w.start for w in plan.step_windows["rec"]}
    assert all(cue.overrun == 0.0 for cue in placed)
    assert abs(placed[1].start - steps[1]) <= 0.3
    assert any("still picture before step 1 is held" in note for note in plan.notes)
    assert not any("overruns" in note for note in plan.notes)


def test_an_overrunning_cue_lands_on_its_step_once_the_still_is_held():
    cues = [
        SimpleNamespace(text="one", at_step=1, align="start"),
        SimpleNamespace(text="two", at_step=2, align="start"),
    ]
    windows = narration_cues.step_windows(EVENTS, functools.partial(map_inverse, MAP), 10.0)
    anchors = [narration_cues.anchor_of(c, windows) for c in cues]
    placed = narration_cues.place(cues, anchors, [7.0, 2.0])
    assert placed[1].overrun > 2.0
    held = hold_at(MAP, still_before_step(EVENTS, 2, floor=0.0), placed[1].overrun)
    windows = narration_cues.step_windows(EVENTS, functools.partial(map_inverse, held), held[-1][0])
    anchors = [narration_cues.anchor_of(c, windows) for c in cues]
    again = narration_cues.place(cues, anchors, [7.0, 2.0])
    assert again[1].overrun == 0.0
    assert narration_cues.overrun_notes("s", again) == []
