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

"""Narration-paced recording (#3390 scope 5): a take recorded with its scene's cues holds before a cue's step until
the cue before it is said, and the planner keeps that hold as footage."""

from __future__ import annotations

import pytest
from app.services.video_studio import take_script
from app.services.video_studio.narration_cues import CUE_GAP, CuePacer
from app.services.video_studio.spec import (VideoSpecError, parse_take_script,
                                            validate_take_script)
from app.services.video_studio.timeline import (_event_active_windows,
                                                estimate_narration_seconds)

_STEPS = [
    {"action": "goto", "url": "https://example.test/"},
    {"action": "click", "text": "Menu"},
    {"action": "click", "text": "Dashboards"},
]
_LONG = "This first sentence is said over the opening screen and runs for several seconds of voice."


def _script(**extra):
    return parse_take_script(validate_take_script({"steps": _STEPS, **extra}))


def test_cues_are_kept_by_the_script_and_a_re_record():
    script = _script(narration_cues=[{"text": _LONG, "at_step": 0}, {"text": "Then the menu.", "at_step": 1}])
    assert [cue.at_step for cue in script.narration_cues] == [0, 1]
    assert "narration_cues" in take_script.RECORDING_PARAMS
    assert "narration_speed" in take_script.RECORDING_PARAMS


@pytest.mark.parametrize(
    "cues",
    [
        [{"text": "a", "at_step": 3}],
        [{"text": "a", "at_step": 1}, {"text": "b", "at_step": 1}],
        [{"text": "a", "at_step": 2}, {"text": "b", "at_step": 1}],
    ],
)
def test_cues_off_the_take_or_out_of_order_are_refused(cues):
    with pytest.raises(VideoSpecError):
        validate_take_script({"steps": _STEPS, "narration_cues": cues})


def test_the_next_cue_step_waits_until_the_cue_before_is_said():
    script = _script(narration_cues=[{"text": _LONG, "at_step": 0}, {"text": "Then the menu.", "at_step": 1}])
    pacer = CuePacer(script.narration_cues, script.narration_speed)
    assert pacer.wait_before(0, 0.5) == 0.0
    pacer.shown(0, 1.0)
    said = estimate_narration_seconds(_LONG, 1.0)
    assert pacer.wait_before(1, 2.0) == pytest.approx(1.0 + said + CUE_GAP - 2.0)
    # A step without a cue never waits; a cue already said never waits.
    assert pacer.wait_before(2, 2.0) == 0.0
    assert pacer.wait_before(1, 1.0 + said + 5) == 0.0


def test_a_faster_voice_holds_less_and_the_end_holds_for_the_last_cue():
    cues = _script(
        narration_cues=[{"text": _LONG, "at_step": 0}, {"text": "Then the menu.", "at_step": 1}]
    ).narration_cues
    slow, fast = CuePacer(cues, 1.0), CuePacer(cues, 1.5)
    slow.shown(0, 0.0)
    fast.shown(0, 0.0)
    assert fast.wait_before(1, 0.0) < slow.wait_before(1, 0.0)
    slow.shown(1, 10.0)
    assert slow.wait_at_end(10.0) == pytest.approx(estimate_narration_seconds("Then the menu.", 1.0))


def test_the_planner_keeps_a_cue_hold_as_footage():
    events = [
        {"step": 0, "action": "goto", "t0": 0.0, "ta": 0.0, "t1": 1.0},
        {"step": 1, "action": "click", "t0": 9.0, "ta": 9.2, "t1": 9.5, "cue_hold": [2.0, 9.0]},
    ]
    windows = _event_active_windows(events)
    assert any(a <= 2.0 and b >= 9.0 for a, b in windows)
