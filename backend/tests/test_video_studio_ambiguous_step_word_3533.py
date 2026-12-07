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

"""One narration word matching two steps is never judged early against one and late against the other (#3533 H5)."""

from __future__ import annotations

from app.services.video_studio import narration_cues, speech_timing

StepWindow = narration_cues.StepWindow


def test_a_word_of_a_cue_tied_to_its_step_is_not_judged_against_another_step() -> None:
    """The cue tied to step 3 says "alerts", the label of step 1 too: judged on step 3 only, on time, no slip."""
    steps = [StepWindow(1, "click", "Alerts", 10.0, 30.0), StepWindow(3, "click", "Alerts triage", 40.0, 50.0)]
    words = speech_timing.paced_words("Alerts triage sorts what needs a look.", 40.0, 3.0)
    cue = narration_cues.PlacedCue(0, "Alerts triage sorts what needs a look.", 3, 40.0, 40.0, 43.0)
    assert narration_cues.sync_slips("rec", words, steps, cues=[cue]) == []


def test_a_word_matching_two_labels_belongs_to_the_nearest_step() -> None:
    """ "reports" names step 1 (shown at 10 s) and step 4 (shown at 41 s); said at 40 s it is step 4's, on time."""
    steps = [StepWindow(1, "click", "Reports", 10.0, 20.0), StepWindow(4, "click", "Reports", 41.0, 50.0)]
    words = speech_timing.paced_words("Reports close the loop.", 40.0, 2.0)
    assert narration_cues.sync_slips("rec", words, steps) == []


def test_a_shared_word_never_gives_an_early_and_a_late_slip() -> None:
    """Said halfway between both steps, the word is judged once, against one step, never both ways."""
    steps = [StepWindow(1, "click", "Reports", 10.0, 20.0), StepWindow(4, "click", "Reports", 40.0, 50.0)]
    words = speech_timing.paced_words("Reports close the loop.", 25.0, 2.0)
    slips = narration_cues.sync_slips("rec", words, steps)
    assert [(slip.step, slip.ahead) for slip in slips] == [(4, True)]


def test_overlapping_multi_word_labels_never_judge_the_shared_word_twice() -> None:
    """The narration "user account settings": "User account" (step 1, 10 s) and "Account settings" (step 2, 41 s) overlap on
    "account" from different first words; said at 40 s the word is step 2's alone, never early and late."""
    steps = [StepWindow(1, "click", "User account", 10.0, 20.0), StepWindow(2, "click", "Account settings", 41.0, 50.0)]
    words = speech_timing.paced_words("User account settings stay with the team.", 40.0, 3.0)
    assert narration_cues.sync_slips("rec", words, steps) == []


def test_two_steps_shown_together_give_the_shared_word_to_the_later_step() -> None:
    """Steps 2 and 5 both named "Reports" and shown at 40 s: said at 34 s, the one slip is step 5's (the later step)."""
    steps = [StepWindow(2, "click", "Reports", 40.0, 45.0), StepWindow(5, "click", "Reports", 40.0, 50.0)]
    words = speech_timing.paced_words("Reports close the loop.", 34.0, 2.0)
    slips = narration_cues.sync_slips("rec", words, steps)
    assert [(slip.step, slip.ahead) for slip in slips] == [(5, True)]


def test_a_real_desync_on_one_step_is_still_reported() -> None:
    """A label said 5 s before its only step still fails: the threshold is unchanged."""
    steps = [StepWindow(1, "click", "Alerts", 10.0, 30.0), StepWindow(2, "click", "Triggers tab", 40.0, 50.0)]
    words = speech_timing.paced_words("Here the triggers decide what happens next.", 35.0, 3.0)
    slips = narration_cues.sync_slips("rec", words, steps)
    assert [(slip.step, slip.ahead) for slip in slips] == [(2, True)]


def test_a_cue_tied_to_its_step_still_slips_when_off_time() -> None:
    """The tied cue is still judged against its own step."""
    steps = [StepWindow(1, "click", "Alerts", 10.0, 30.0), StepWindow(3, "click", "Alerts triage", 40.0, 50.0)]
    words = speech_timing.paced_words("Alerts triage sorts what needs a look.", 34.0, 3.0)
    cue = narration_cues.PlacedCue(0, "Alerts triage sorts what needs a look.", 3, 40.0, 34.0, 37.0)
    slips = narration_cues.sync_slips("rec", words, steps, cues=[cue])
    assert [(slip.step, slip.ahead) for slip in slips] == [(3, True)]
