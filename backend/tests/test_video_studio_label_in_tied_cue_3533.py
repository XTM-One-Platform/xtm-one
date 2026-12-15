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

"""A step label said on time inside another step's tied cue is on time for its own step (#3533 H5 follow-up).

The shape: a cue tied to step 14 (no label) says "XTM One"; step 13, shown 1.1 s earlier, is labelled
"provisioned by XTM One (row 1)". The label search skipped the tied words and landed on the next free "XTM One",
27 s later, and reported step 13 late.
"""

from __future__ import annotations

from app.services.video_studio import (narration_cues, quality, speech_timing,
                                       timeline)
from app.services.video_studio.spec import parse_video_spec

StepWindow = narration_cues.StepWindow
TIED = "XTM One set up these playbooks itself."
FREE = "Later on, XTM One keeps them current."


def _shape(
    cue_at: float,
) -> tuple[list[StepWindow], list[speech_timing.SpokenWord], narration_cues.PlacedCue]:
    steps = [
        StepWindow(13, "click", "provisioned by XTM One (row 1)", 65.9, 67.0),
        StepWindow(14, "click", "", 67.0, 90.0),
    ]
    tied = speech_timing.paced_words(TIED, cue_at, 3.0)
    free = speech_timing.paced_words(FREE, 92.0, 3.0)
    cue = narration_cues.PlacedCue(1, TIED, 14, 67.0, cue_at, cue_at + 3.0)
    return steps, [*tied, *free], cue


def test_a_label_said_inside_another_steps_tied_cue_on_time_is_no_slip() -> None:
    steps, words, cue = _shape(67.0)
    assert narration_cues.sync_slips("A02-S5", words, steps, cues=[cue]) == []


def test_a_label_inside_a_tied_cue_beyond_tolerance_still_falls_back_to_the_free_search() -> None:
    """The cue said 10.2 s early: its own step slips, and step 13's label is still judged (no false clearance)."""
    steps, words, cue = _shape(56.8)
    slips = narration_cues.sync_slips("A02-S5", words, steps, cues=[cue])
    assert (14, True) in [(slip.step, slip.ahead) for slip in slips]
    assert 13 in [slip.step for slip in slips]


def test_the_clause_b_shape_still_holds() -> None:
    """A tied cue's word is never judged late against another step it does not name on time."""
    steps = [StepWindow(1, "click", "Alerts", 10.0, 30.0), StepWindow(3, "click", "Alerts triage", 40.0, 50.0)]
    words = speech_timing.paced_words("Alerts triage sorts what needs a look.", 40.0, 3.0)
    cue = narration_cues.PlacedCue(0, "Alerts triage sorts what needs a look.", 3, 40.0, 40.0, 43.0)
    assert narration_cues.sync_slips("rec", words, steps, cues=[cue]) == []


TAKE = "0f3c4a55-8a5b-4d2e-9a3a-2b1b4c5d6e7f"


def _scene_slips(tied_step: int) -> list[narration_cues.SyncSlip]:
    events = [
        {"step": 0, "action": "click", "label": "Overview", "t0": 3.5, "ta": 4.0, "t1": 4.3, "ok": True},
        {
            "step": 1,
            "action": "click",
            "label": "provisioned by XTM One (row 1)",
            "t0": 19.5,
            "ta": 20.0,
            "t1": 20.3,
            "ok": True,
        },
        {"step": 2, "action": "click", "label": "", "t0": 20.6, "ta": 21.1, "t1": 21.4, "ok": True},
    ]
    take = timeline.TakeMedia(TAKE, 70.0, 1600, 900, 1.0, 30, 2100, events=events)
    scene = {
        "id": "rec",
        "type": "recording",
        "take_id": TAKE,
        "idle": {"mode": "off"},
        "narration_cues": [
            {"text": "Every signal starts here.", "at_step": 0},
            {"text": TIED, "at_step": tied_step},
            {"text": FREE, "at_seconds": 48.0},
        ],
    }
    spec = parse_video_spec({"title": "Cues", "voiceover": {"enabled": False}, "scenes": [scene]})
    plan = timeline.plan(spec, timeline.PlanMedia(takes={TAKE: take}, voices={}), fps=30, theme={"logo": None})
    facts = quality.ContentFacts()
    facts.narration = dict(plan.narration_spans)
    facts.steps, facts.cued = dict(plan.step_windows), dict(plan.narration_cues)
    return quality.narration_sync_slips(spec, facts)


def test_the_scene_shape_gives_no_narration_sync_finding() -> None:
    """Scene level: the cue tied to the unlabelled step says the previous step's label 1.1 s after it shows."""
    assert [slip.step for slip in _scene_slips(2)] == []
