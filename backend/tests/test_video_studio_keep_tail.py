"""A recording scene's real-time tail (``RecordingScene.keep_tail_seconds``).

A take that ends on a still wait then a state that appears late and animates
(a toast, an "applying" state): the idle cut removes the still wait, and the
tail the scene keeps plays at real speed - never compressed, never sped up -
and reads as motion, never dead air. Without the field nothing changes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.services.video_studio import pace, timeline
from app.services.video_studio.quality import ContentFacts, content_findings
from app.services.video_studio.spec import (IdleCompression, authored_spec,
                                            parse_video_spec)

TAKE = "00000000-0000-0000-0000-00000000a7a1"

# A click at 1 s, an 8 s still wait, a late toast at 10 s that animates to the end at 13 s.
EVENTS = [
    {"step": 0, "action": "click", "t0": 0.8, "ta": 1.0, "t1": 1.1, "ok": True, "label": "Decide"},
    {"step": 1, "action": "wait", "t0": 1.2, "ta": 1.2, "t1": 9.9, "ok": True},
]
DURATION = 13.0


def _take() -> timeline.TakeMedia:
    return timeline.TakeMedia(TAKE, DURATION, 1600, 900, 2.0, 60, int(DURATION * 60), events=EVENTS)


def _map(mode: str, keep_tail: float = 0.0, speed: float = 1.0):
    idle = IdleCompression(mode=mode)
    return timeline.build_time_map(
        duration=DURATION,
        trim_start=0.0,
        trim_end=None,
        speed=speed,
        idle_mode=idle.mode,
        idle_threshold=idle.threshold,
        idle_speed=idle.speed,
        events=EVENTS,
        keep_tail=keep_tail,
    )


def _rate_over(points, a: float, b: float) -> float:
    """Recording seconds per output second between recording seconds *a* and *b*."""
    return (b - a) / (timeline.map_inverse(points, b) - timeline.map_inverse(points, a))


def test_the_idle_cut_compresses_the_animated_tail_without_the_field():
    points = _map("cut")
    # The last 3 s play well under 3 s: the defect this field fixes.
    assert timeline.map_inverse(points, 13.0) - timeline.map_inverse(points, 10.0) < 1.0


def test_the_kept_tail_plays_at_real_speed_and_the_pause_before_it_is_still_cut():
    points = _map("cut", keep_tail=3.0)
    assert _rate_over(points, 10.0, 13.0) == pytest.approx(1.0, abs=1e-3)
    # The 8 s still wait before it is cut: the whole scene is far shorter than the take.
    assert points[-1][0] < 6.0
    # Frame by frame: every output second of the tail shows a new recording second.
    begin, end = timeline.tail_window(points, 3.0)
    assert end - begin == pytest.approx(3.0, abs=1e-3)


@pytest.mark.parametrize("mode", ["cut", "compress", "off"])
def test_the_points_before_the_tail_map_as_without_it(mode):
    plain, tailed = _map(mode), _map(mode, keep_tail=3.0)
    for src in (0.5, 1.0, 1.1, 2.0, 9.0):
        assert timeline.map_inverse(tailed, src) == pytest.approx(timeline.map_inverse(plain, src), abs=1e-6)


def test_the_tail_undoes_the_scene_speed():
    points = _map("cut", keep_tail=2.0, speed=2.0)
    assert timeline.map_inverse(points, 13.0) - timeline.map_inverse(points, 11.0) == pytest.approx(2.0, abs=1e-3)


def test_kept_end_keeps_the_tail_past_end_hold_ms():
    take = _take()
    assert timeline.kept_end(take, SimpleNamespace(trim_start=0.0, trim_end=None, end_hold_ms=300)) == pytest.approx(
        10.2
    )
    with_tail = SimpleNamespace(trim_start=0.0, trim_end=12.5, end_hold_ms=300, keep_tail_seconds=3.0)
    assert timeline.kept_end(take, with_tail) == 12.5


def test_no_tail_window_without_the_field():
    assert timeline.tail_window(_map("cut"), None) is None
    assert timeline.tail_window([(0.0, 0.0)], 3.0) is None


def _dead_air(keep_tail: float | None):
    scene = {"id": "s1", "type": "recording", "take_id": TAKE, "idle": {"mode": "cut"}}
    if keep_tail:
        scene["keep_tail_seconds"] = keep_tail
    authored = authored_spec({"title": "Tail", "freestyle": True, "scenes": [scene]})
    spec = parse_video_spec(authored)
    take = _take()
    plan = timeline.estimate_plan(spec, {TAKE: take})
    report = pace.report(plan.document, {TAKE: take}, plan.narration_spans, spec)
    facts = ContentFacts(takes={TAKE: take}, ready_takes={TAKE}, narration=dict(plan.narration_spans))
    findings = [f for f in content_findings(spec, plan.document, facts, authored) if f.kind == "dead_air"]
    return report.scenes[0], findings, plan


def test_an_animating_tail_is_no_dead_air():
    scene, findings, plan = _dead_air(3.0)
    assert findings == []
    assert scene.dead_air <= pace.DEAD_AIR_SECONDS
    [planned] = [s for s in plan.document["scenes"] if s["id"] == "s1"]
    points = [tuple(p) for p in planned["time_map"]]
    assert timeline.map_inverse(points, 13.0) - timeline.map_inverse(points, 10.0) == pytest.approx(3.0, abs=1e-3)


def test_the_field_is_validated():
    base = {"title": "Tail", "freestyle": True}
    with pytest.raises(ValueError):
        parse_video_spec(
            authored_spec(
                {**base, "scenes": [{"id": "s", "type": "recording", "take_id": TAKE, "keep_tail_seconds": 11}]}
            )
        )
    spec = parse_video_spec(authored_spec({**base, "scenes": [{"id": "s", "type": "recording", "take_id": TAKE}]}))
    assert spec.scenes[0].keep_tail_seconds is None
