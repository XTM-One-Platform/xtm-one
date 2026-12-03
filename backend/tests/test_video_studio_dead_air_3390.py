"""Dead air on a recording scene (issue #3390, slice 2).

A recording scene that holds a still picture - the cursor still, the page
unchanged - with no narration over it for more than 2 s is a blocking
``dead_air`` finding, naming the trim, the idle cut and the narration cues as
fixes. Still screen under the voice stays the ``pace`` advisory; a still
stretch of 2 s or less, or one the narration covers, is no dead air.
"""

from __future__ import annotations

import pytest

from app.services.video_studio import pace, timeline
from app.services.video_studio.quality import ContentFacts, content_findings
from app.services.video_studio.spec import authored_spec, parse_video_spec

TAKE = "00000000-0000-0000-0000-000000003390"


def _plan(wait_seconds: float, narration: str | None):
    events = [
        {"step": 0, "action": "click", "t0": 0.2, "ta": 0.6, "t1": 0.7, "ok": True},
        {"step": 1, "action": "wait", "t0": 0.8, "ta": 0.8, "t1": 0.8 + wait_seconds, "ok": True},
        {
            "step": 2,
            "action": "click",
            "t0": 0.9 + wait_seconds,
            "ta": 1.2 + wait_seconds,
            "t1": 1.3 + wait_seconds,
            "ok": True,
        },
    ]
    take = timeline.TakeMedia(TAKE, 2.5 + wait_seconds, 1600, 900, 2.0, 60, 750, events=events)
    scene = {"id": "s1", "type": "recording", "take_id": TAKE, "idle": {"mode": "off"}}
    if narration:
        scene["narration"] = narration
    authored = authored_spec({"title": "Dead air", "freestyle": True, "scenes": [scene]})
    spec = parse_video_spec(authored)
    plan = timeline.estimate_plan(spec, {TAKE: take})
    return authored, spec, plan, take


def _dead_air(authored, spec, plan, take):
    facts = ContentFacts(takes={TAKE: take}, ready_takes={TAKE}, narration=dict(plan.narration_spans))
    return [f for f in content_findings(spec, plan.document, facts, authored) if f.kind == "dead_air"]


def test_a_silent_still_hold_past_2_s_is_a_blocking_finding_with_its_fixes():
    authored, spec, plan, take = _plan(6.0, None)
    report = pace.report(plan.document, {TAKE: take}, plan.narration_spans, spec)
    [scene] = report.scenes
    assert scene.dead_air == pytest.approx(6.0 - 0.9 - 0.3, abs=0.5)
    [finding] = _dead_air(authored, spec, plan, take)
    assert finding.scene_id == "s1" and finding.severity == "dense"
    for fix in ("trim_start", "idle.mode cut", "narration_cues"):
        assert fix in finding.message


def test_a_short_still_hold_is_no_dead_air():
    authored, spec, plan, take = _plan(1.5, None)
    assert _dead_air(authored, spec, plan, take) == []


def test_a_still_hold_the_narration_covers_is_no_dead_air():
    words = " ".join(["word"] * 30)
    authored, spec, plan, take = _plan(6.0, words)
    assert _dead_air(authored, spec, plan, take) == []


def test_dead_air_in_reads_the_gap_outside_motion_and_voice():
    planned = {"time_map": [[0.0, 0.0], [10.0, 10.0]], "cursor": {"samples": []}}
    events = [{"action": "click", "t0": 1.0, "t1": 1.2, "ok": True}]
    take = type("T", (), {"events": events})()
    longest, since = pace.dead_air_in(planned, take, (2.1, 5.0))
    # Busy: the click 0.7-2.1, the voice 2.1-5.0; silent still 0-0.7 and 5.0-10.0.
    assert longest == pytest.approx(5.0) and since == pytest.approx(5.0)
    assert pace.dead_air_in({"time_map": [[0, 0]]}, take, None) == (0.0, 0.0)


def test_the_silence_between_narration_cues_is_dead_air():
    planned = {"time_map": [[0.0, 0.0], [10.0, 10.0]], "cursor": {"samples": []}}
    take = type("T", (), {"events": []})()
    # The whole narration span 0-10 s, said in two cues 0-2 and 7-10: 2-7 is silent and still.
    assert pace.dead_air_in(planned, take, (0.0, 10.0)) == (0.0, 0.0)
    longest, since = pace.dead_air_in(planned, take, (0.0, 10.0), [(0.0, 2.0), (7.0, 10.0)])
    assert longest == pytest.approx(5.0) and since == pytest.approx(2.0)
