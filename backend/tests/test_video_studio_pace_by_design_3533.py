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

"""A clean film reaches zero pace findings without dismissing one (issue #3533): a long continuous take kept whole by
design (H1), a hold its narration describes never counted as still screen (H2)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.services.video_studio import pace, timeline
from app.services.video_studio.quality import ContentFacts, content_findings
from app.services.video_studio.spec import authored_spec, parse_video_spec

TAKES = [f"00000000-0000-0000-0000-00000003533{i}" for i in range(3)]


def _take(take_id: str, seconds: float, *, idle_from: float | None = None, idle: float = 0.0) -> timeline.TakeMedia:
    """A take clicking every second; with *idle_from*, a wait of *idle* seconds there and nothing else meanwhile."""
    events: list[dict[str, Any]] = []
    t, step = 0.0, 0
    while t < seconds:
        if idle_from is not None and idle_from <= t < idle_from + idle:
            events.append({"step": step, "action": "wait", "t0": t, "ta": t, "t1": t + idle, "ok": True})
            t += idle
        else:
            events.append({"step": step, "action": "click", "t0": t + 0.1, "ta": t + 0.5, "t1": t + 0.6, "ok": True})
            t += 1.0
        step += 1
    return timeline.TakeMedia(take_id, seconds + 1.2, 1600, 900, 2.0, 60, int((seconds + 1.2) * 60), events=events)


def _demo(count: int, quality: dict[str, Any] | None = None) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "title": "Demo",
        "freestyle": True,
        "scenes": [
            {"id": f"r{i}", "type": "recording", "take_id": TAKES[i], "idle": {"mode": "off"}} for i in range(count)
        ],
    }
    if quality is not None:
        raw["quality"] = quality
    return authored_spec(raw)


def _pace(authored: dict[str, Any], takes: dict[str, timeline.TakeMedia]) -> tuple[list[tuple[str | None, str]], str]:
    spec = parse_video_spec(authored)
    plan = timeline.estimate_plan(spec, takes)
    facts = ContentFacts(takes=dict(takes), ready_takes=set(takes), narration=dict(plan.narration_spans))
    found = [
        (f.scene_id, f.message) for f in content_findings(spec, plan.document, facts, authored) if f.kind == "pace"
    ]
    summary = pace.report(plan.document, takes, plan.narration_spans, spec).summary()
    return found, summary


# ── H1. A long continuous take ────────────────────────────────────────────


def test_a_busy_demo_recording_over_45_s_is_kept_whole_by_design_with_no_finding() -> None:
    takes = {TAKES[0]: _take(TAKES[0], 55.0), TAKES[1]: _take(TAKES[1], 10.0)}
    found, summary = _pace(_demo(2), takes)
    assert found == []
    assert "one continuous take each, over 45 s by design: `r0`" in summary


def test_a_long_take_with_dead_air_keeps_its_advisory_without_offering_dismissal() -> None:
    takes = {TAKES[0]: _take(TAKES[0], 55.0, idle_from=20.0, idle=6.0), TAKES[1]: _take(TAKES[1], 10.0)}
    found, summary = _pace(_demo(2), takes)
    [(scene_id, said)] = [row for row in found if "over 45 s" in row[1]]
    assert scene_id == "r0" and "dismiss" not in said and "keep it as one take" in said
    assert "by design" not in summary


def test_a_bound_the_author_set_is_always_held() -> None:
    takes = {TAKES[0]: _take(TAKES[0], 55.0), TAKES[1]: _take(TAKES[1], 10.0)}
    found, _ = _pace(_demo(2, {"longest_scene_seconds": 45}), takes)
    assert [scene_id for scene_id, said in found if "over 45 s" in said] == ["r0"]


def test_a_late_cue_or_a_still_stretch_is_no_continuous_take() -> None:
    assert pace.ScenePace("r", 50.0).continuous()
    assert not pace.ScenePace("r", 50.0, overrun=0.6).continuous()
    assert not pace.ScenePace("r", 50.0, longest_still=3.5).continuous()
    assert not pace.ScenePace("r", 50.0, dead_air=1.6).continuous()
    report = pace.PaceReport(
        [pace.ScenePace("r", 50.0, overrun=0.6)], recordings={"r"}, longest_scene=45.0, continuous_takes=True
    )
    assert [scene_id for scene_id, _ in report.flagged()] == ["r"]
    # Not a recording: never a continuous take, the split advice stays.
    card = pace.PaceReport([pace.ScenePace("c", 50.0)], recordings=set(), longest_scene=45.0, continuous_takes=True)
    assert "split it" in card.flagged()[0][1]


# ── H2. A hold the narration describes ────────────────────────────────────


def _held_take() -> timeline.TakeMedia:
    events = [
        {"step": 0, "action": "click", "t0": 0.2, "ta": 0.6, "t1": 0.7, "ok": True, "label": "Open the catalog"},
        {"step": 1, "action": "wait", "t0": 0.8, "ta": 0.8, "t1": 8.8, "ok": True, "label": "Risk score figure"},
        {"step": 2, "action": "click", "t0": 8.9, "ta": 9.2, "t1": 9.3, "ok": True, "label": "Close"},
    ]
    return timeline.TakeMedia(TAKES[2], 10.5, 1600, 900, 2.0, 60, 630, events=events)


def _planned() -> dict[str, Any]:
    return {"time_map": [[0.0, 0.0], [10.5, 10.5]], "cursor": {"samples": []}}


def _cue(step: int, text: str, start: float, end: float) -> SimpleNamespace:
    return SimpleNamespace(step=step, text=text, start=start, end=end, overrun=0.0)


def test_a_hold_its_cue_describes_is_not_still_screen() -> None:
    take = _held_take()
    told = pace.described(take, [_cue(1, "The risk score sums every exposure.", 101.0, 108.5)], 100.0)
    assert told == [(1.0, 8.5)]
    _all, longest, _from = pace.still_under(_planned(), take, (0.5, 9.0), told)
    assert longest <= pace.STILL_SECONDS


def test_an_idle_hold_or_a_cue_naming_something_else_keeps_the_still_screen() -> None:
    take = _held_take()
    _all, longest, _from = pace.still_under(_planned(), take, (0.5, 9.0))
    assert longest > pace.STILL_SECONDS
    # A cue tied to the hold whose sentence says nothing of what it shows.
    told = pace.described(take, [_cue(1, "Now we wait a little.", 101.0, 108.5)], 100.0)
    assert told == []
    # A cue describing the hold but tied to another step.
    assert pace.described(take, [_cue(0, "The risk score sums every exposure.", 101.0, 108.5)], 100.0) == []


def test_a_skipped_step_or_a_generic_action_word_describes_nothing() -> None:
    take = _held_take()
    take.events[1]["ok"] = False
    # The hold's step was skipped: nothing of it showed, its label covers no still screen.
    assert pace.described(take, [_cue(1, "The risk score sums every exposure.", 101.0, 108.5)], 100.0) == []
    # "open" names the action, not what the step shows.
    assert pace.described(_held_take(), [_cue(0, "We open it now.", 100.2, 100.7)], 100.0) == []
    told = pace.described(_held_take(), [_cue(0, "The catalog lists them.", 100.2, 100.7)], 100.0)
    # Clipped to the window step 0 is on screen (from 0.6 s).
    assert [pytest.approx(span) for span in told] == [(0.6, 0.7)]


def test_a_cue_talking_over_a_later_idle_hold_covers_only_its_own_step() -> None:
    take = _held_take()
    # Tied to the click step "Open the catalog", it keeps talking over the idle wait of step 1.
    told = pace.described(take, [_cue(0, "The catalog lists every risk.", 100.2, 108.5)], 100.0, _planned())
    assert [pytest.approx(span) for span in told] == [(0.6, 0.8)]
    _all, longest, _from = pace.still_under(_planned(), take, (0.5, 9.0), told)
    assert longest > pace.STILL_SECONDS


def test_a_step_the_scene_trims_away_covers_no_hold() -> None:
    take = _held_take()
    # The scene plays the recording from 0.7 s: step 0 ("Open the catalog", shown at 0.6 s) is trimmed away, the
    # hold of step 1 (shown at 0.8 s) is kept.
    trimmed = {"time_map": [[0.0, 0.7], [9.8, 10.5]], "cursor": {"samples": []}}
    assert pace.described(take, [_cue(0, "The catalog lists every risk.", 100.0, 108.5)], 100.0, trimmed) == []
    # A kept step still covers its own window.
    told = pace.described(take, [_cue(1, "The risk score sums every exposure.", 100.0, 108.5)], 100.0, trimmed)
    assert told and all(hi > lo for lo, hi in told)


@pytest.mark.parametrize("text", ["", "a b"])
def test_a_label_of_short_words_describes_nothing(text: str) -> None:
    take = timeline.TakeMedia(
        TAKES[2], 3.0, 1600, 900, 2.0, 60, 180, events=[{"step": 0, "action": "wait", "label": text}]
    )
    assert pace.described(take, [_cue(0, "a b c", 0.0, 2.0)], 0.0) == []
