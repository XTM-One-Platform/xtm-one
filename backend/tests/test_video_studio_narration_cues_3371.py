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

"""Narration cues anchored to recording steps, and the narration-to-screen check (#3371)."""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest
from app.services.video_studio import (narration_cues, quality, speech_timing,
                                       timeline)
from app.services.video_studio.spec import parse_video_spec
from pydantic import ValidationError

TAKE = "0f3c4a55-8a5b-4d2e-9a3a-2b1b4c5d6e7f"
THEME = {"logo": None}


def _events() -> list[dict]:
    """A 70 s take: four pages opened at 4, 20, 38 and 55 s, each with an idle wait after it."""
    events = []
    for step, (at, label) in enumerate(
        [(4.0, "Overview"), (20.0, "Alerts"), (38.0, "Triggers tab"), (55.0, "Reports")]
    ):
        events.append(
            {"step": step, "action": "click", "label": label, "t0": at - 0.5, "ta": at, "t1": at + 0.3, "ok": True}
        )
    return events


def _take() -> timeline.TakeMedia:
    return timeline.TakeMedia(TAKE, 70.0, 1600, 900, 1.0, 30, 2100, events=_events())


def _spec(scene: dict) -> object:
    return parse_video_spec(
        {
            "title": "Cues",
            "voiceover": {"enabled": False},
            "scenes": [{"id": "rec", "type": "recording", "take_id": TAKE, "idle": {"mode": "off"}, **scene}],
        }
    )


CUES = [
    {"text": "Every signal starts here.", "at_step": 0},
    {"text": "Alerts gather what needs a look.", "at_step": 1},
    {"text": "Triggers decide what happens next.", "at_step": 2},
    {"text": "Reports close the loop.", "at_step": 3},
]


def _plan(scene: dict, voices: dict | None = None) -> timeline.TimelinePlan:
    media = timeline.PlanMedia(takes={TAKE: _take()}, voices=voices or {})
    return timeline.plan(_spec(scene), media, fps=30, theme=THEME)


def test_a_cue_is_tied_to_one_anchor() -> None:
    with pytest.raises(ValidationError, match="one of at_step or at_seconds"):
        _spec({"narration_cues": [{"text": "x"}]})
    with pytest.raises(ValidationError, match="one of at_step or at_seconds"):
        _spec({"narration_cues": [{"text": "x", "at_step": 1, "at_seconds": 2.0}]})


def test_cues_are_said_as_one_line() -> None:
    scene = _spec({"narration_cues": CUES}).scenes[0]
    assert scene.narration == " ".join(cue["text"] for cue in CUES)
    with pytest.raises(ValidationError, match="either narration or narration_cues"):
        _spec({"narration": "something else", "narration_cues": CUES})


def test_steps_on_screen_in_the_scene_timeline() -> None:
    plan = _plan({"narration": "A short line.", "trim_start": 2.0})
    windows = plan.step_windows["rec"]
    assert [w.step for w in windows] == [0, 1, 2, 3]
    # Trimmed 2 s, idle off, speed 1: each step shows 2 s earlier in the scene.
    assert windows[0].start == pytest.approx(2.0, abs=0.01)
    assert windows[2].start == pytest.approx(36.0, abs=0.01)
    assert windows[0].end == pytest.approx(windows[1].start)


def test_each_cue_lands_on_its_step_in_one_continuous_scene() -> None:
    """Acceptance: a 70 s continuous recording with 4 cues, each cue's first word within 0.3 s of its step."""
    plan = _plan({"narration_cues": CUES})
    placed = plan.narration_cues["rec"]
    steps = {w.step: w.start for w in plan.step_windows["rec"]}
    for cue in placed:
        assert abs(cue.start - steps[cue.step]) <= 0.3
    assert len(plan.document["scenes"]) == 1
    # One voice track: one narration span for the scene, from the first cue to the last.
    assert plan.narration_starts["rec"] == pytest.approx(placed[0].start)
    assert plan.narration_spans["rec"][1] == pytest.approx(placed[-1].end)
    assert not any("overruns" in note for note in plan.notes)


def test_a_cue_too_long_for_its_step_is_said_as_an_overrun() -> None:
    long = "This sentence keeps on going far past the moment the next page opens on screen " * 2
    cues = [{"text": long.strip(), "at_step": 1}, {"text": "Triggers decide.", "at_step": 1, "align": "start"}]
    plan = _plan({"narration_cues": cues})
    late = [cue for cue in plan.narration_cues["rec"] if cue.overrun > 0]
    assert len(late) == 1 and late[0].index == 1 and late[0].collides_with == 0
    note = next(note for note in plan.notes if "overruns" in note)
    assert "cue 2" in note and "step 1" in note and "cue 1" in note


def test_an_end_aligned_cue_ends_on_its_step() -> None:
    plan = _plan({"narration_cues": [{"text": "Now open the next page.", "at_step": 2, "align": "end"}]})
    cue = plan.narration_cues["rec"][0]
    steps = {w.step: w.start for w in plan.step_windows["rec"]}
    assert cue.end == pytest.approx(steps[2], abs=0.01)


def test_steps_outside_the_kept_interval_are_left_out() -> None:
    """A step trimmed away (before trim_start, after trim_end) anchors no cue and enters no sync check."""
    plan = _plan({"narration": "A short line.", "trim_start": 10.0, "trim_end": 50.0})
    assert [w.step for w in plan.step_windows["rec"]] == [1, 2]
    cued = _plan({"narration_cues": [{"text": "Every signal starts here.", "at_step": 0}], "trim_start": 10.0})
    assert cued.narration_cues["rec"][0].anchor is None


def test_an_end_aligned_cue_on_time_is_no_slip() -> None:
    """An ``align: end`` cue is judged by the end of its last word against its step, not by its first word."""
    steps = [narration_cues.StepWindow(2, "click", "Triggers tab", 40.0, 50.0)]
    words = speech_timing.paced_words("Now open the next page.", 37.0, 3.0)
    cue = narration_cues.PlacedCue(0, "Now open the next page.", 2, 40.0, 37.0, 40.0, align="end")
    assert narration_cues.sync_slips("rec", words, steps, cues=[cue]) == []
    late = speech_timing.paced_words("Now open the next page.", 40.0, 3.0)
    late_cue = narration_cues.PlacedCue(0, "Now open the next page.", 2, 40.0, 40.0, 43.0, align="end")
    assert len(narration_cues.sync_slips("rec", late, steps, cues=[late_cue])) == 1


def test_a_string_narration_plans_as_before() -> None:
    """No cue: the scene, its narration and its time map are what the planner made before."""
    plan = _plan({"narration": "Every signal starts here."})
    assert plan.narration_cues == {}
    assert plan.narration_starts["rec"] == pytest.approx(0.35)


def test_measured_cue_lengths_place_the_cues() -> None:
    plan = _plan({"narration_cues": CUES}, voices={"rec": timeline.VoiceMedia(8.0, (2.0, 2.0, 2.0, 2.0))})
    placed = plan.narration_cues["rec"]
    assert [round(c.end - c.start, 3) for c in placed] == [2.0, 2.0, 2.0, 2.0]


def test_the_save_flags_a_narration_ahead_of_its_screen() -> None:
    """Acceptance: naming the triggers 5 s before the triggers tab shows fails the save check."""
    steps = [narration_cues.StepWindow(2, "click", "Triggers tab", 40.0, 50.0)]
    words = speech_timing.paced_words("Here the triggers decide what happens next.", 35.0, 3.0)
    slips = narration_cues.sync_slips("rec", words, steps)
    assert len(slips) == 1
    slip = slips[0]
    assert slip.ahead and slip.words == "triggers" and slip.step == 2
    assert slip.shown_at == 40.0 and slip.spoken_at == pytest.approx(35.4, abs=0.3)
    sentence = slip.sentence()
    assert "narration ahead of screen" in sentence and '"triggers"' in sentence and "step 2" in sentence
    assert "40.0 s" in sentence


def test_a_narration_on_time_is_no_slip() -> None:
    steps = [narration_cues.StepWindow(2, "click", "Triggers tab", 40.0, 50.0)]
    words = speech_timing.paced_words("The triggers decide.", 39.5, 2.0)
    assert narration_cues.sync_slips("rec", words, steps) == []


def test_the_save_check_reports_narration_sync() -> None:
    spec = _spec({"narration": "The triggers decide what happens next, before anything else is shown."})
    plan = _plan({"narration": "The triggers decide what happens next, before anything else is shown."})
    facts = quality.ContentFacts()
    facts.narration = dict(plan.narration_spans)
    facts.steps, facts.cued = dict(plan.step_windows), dict(plan.narration_cues)
    slips = quality.narration_sync_slips(spec, facts)
    assert [(s.step, s.ahead) for s in slips] == [(2, True)]


def _wav(path, runs: list[tuple[float, float]], seconds: float, rate: int = 16000) -> None:
    samples = np.zeros(int(seconds * rate), dtype=np.float32)
    t = np.arange(len(samples)) / rate
    for a, b in runs:
        inside = (t >= a) & (t < b)
        samples[inside] = 0.3 * np.sin(2 * np.pi * 220 * t[inside])
    pcm = (samples * 32767).astype("<i2").tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    path.write_bytes(header + fmt + b"data" + struct.pack("<I", len(pcm)) + pcm)


def test_retime_lays_each_cue_on_its_start(tmp_path) -> None:
    """One take of two cues: silence put before the second so its first word lands where it was placed."""
    source, out = tmp_path / "take.wav", tmp_path / "laid.wav"
    _wav(source, [(0.0, 1.0), (1.3, 2.3)], 2.5)
    texts = ["One two three.", "Four five six."]
    bounds = narration_cues.cue_bounds(str(source), texts)
    assert bounds is not None and bounds[1][0] == pytest.approx(1.3, abs=0.05)
    shifts = narration_cues.retime(str(source), texts, [10.0, 14.0], str(out))
    assert shifts is not None and shifts[0] == 0.0 and shifts[1] == pytest.approx(4.0 - 1.3, abs=0.05)
    laid, rate = speech_timing.read_wav(out)
    runs = speech_timing.voiced_runs(laid, rate)
    assert runs[-1][0] == pytest.approx(4.0, abs=0.05)
    assert len(laid) / rate == pytest.approx(2.5 + shifts[1], abs=0.01)


def test_laid_pieces_say_where_retime_puts_each_cue(tmp_path: Path) -> None:
    """The pieces the editor's preview plays the take by are the ones :func:`retime` writes: each cue's first word at
    the same second of the laid take (#3443: the preview said a cued take as it is, ahead of its steps)."""
    source, out = tmp_path / "take.wav", tmp_path / "laid.wav"
    _wav(source, [(0.0, 1.0), (1.3, 2.3)], 2.5)
    texts = ["One two three.", "Four five six."]
    bounds = narration_cues.cue_bounds(str(source), texts)
    assert bounds is not None
    pieces = narration_cues.laid_pieces(bounds, [10.0, 14.0], 2.5)
    assert pieces is not None and len(pieces) == 2
    assert pieces[0].take_from == 0.0 and pieces[0].shift == 0.0
    assert pieces[1].take_to == pytest.approx(2.5)
    narration_cues.retime(str(source), texts, [10.0, 14.0], str(out))
    laid, rate = speech_timing.read_wav(out)
    second_word = speech_timing.voiced_runs(laid, rate)[-1][0]
    assert bounds[1][0] + pieces[1].shift == pytest.approx(second_word, abs=0.05)
    assert pieces[1].as_dict()["at"] == pytest.approx(pieces[1].take_from + pieces[1].shift, abs=1e-3)
    assert narration_cues.laid_pieces(bounds, [10.0], 2.5) is None


def test_measured_lengths_reads_each_cue_in_the_take(tmp_path) -> None:
    source = tmp_path / "take.wav"
    _wav(source, [(0.0, 1.0), (1.3, 2.3)], 2.5)
    lengths = narration_cues.measured_lengths(str(source), ["One two three.", "Four five six."])
    assert lengths is not None and lengths[0] == pytest.approx(1.3, abs=0.05)
