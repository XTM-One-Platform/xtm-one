"""A scroll the page drew under 20 fps (issue #3390, scope 9).

A scroll or wheel step whose page drew under 20 frames a second for more than
0.3 s plays as a scroll that moves, stops, then jumps to the end, whatever the
capture kept (its frames between drawn from two keyframes or held). It is a
blocking ``stalled_scroll`` finding on every scene showing it, naming the step,
its time in the scene and the fixes; a scroll trimmed out of the scene, a brief
one or one the page drew at 20 fps or more is none.
"""

from __future__ import annotations

from app.services.video_studio import scroll_pacing, timeline
from app.services.video_studio.quality import ContentFacts, content_findings
from app.services.video_studio.render_checks import BLOCKING_SEVERITIES
from app.services.video_studio.spec import authored_spec, parse_video_spec

TAKE = "85171df7-0000-0000-0000-000000003390"


def _wheel(step: int, start: float, end: float, drew: float, *, key: str = "page_limited") -> dict:
    scroll = {"t": [start, end], "paced": True, "painted": drew, "fps": 30.0, key: drew, "scroller": "window"}
    return {"step": step, "action": "wheel", "t0": start - 0.1, "ta": start, "t1": end, "ok": True, "scrolls": [scroll]}


def _events(drew: float = 0.0, seconds: float = 2.5) -> list[dict]:
    events = [
        {"step": i, "action": "click", "t0": 1.0 + i * 2, "ta": 1.3 + i * 2, "t1": 1.4 + i * 2, "ok": True}
        for i in range(11)
    ]
    events.append(_wheel(11, 30.0, 30.0 + seconds, drew))
    return events


def _findings(events: list[dict], trim: tuple[float, float] = (25.6, 42.6)) -> list:
    take = timeline.TakeMedia(TAKE, 45.0, 1600, 900, 2.0, 30, 1350, events=events)
    scene = {
        "id": "CO2-dashboard",
        "type": "recording",
        "take_id": TAKE,
        "trim_start": trim[0],
        "trim_end": trim[1],
        "idle": {"mode": "off"},
    }
    authored = authored_spec({"title": "Stalled scroll", "freestyle": True, "scenes": [scene]})
    spec = parse_video_spec(authored)
    plan = timeline.estimate_plan(spec, {TAKE: take})
    facts = ContentFacts(takes={TAKE: take}, ready_takes={TAKE}, narration=dict(plan.narration_spans))
    return [f for f in content_findings(spec, plan.document, facts, authored) if f.kind == "stalled_scroll"]


def test_a_wheel_the_page_drew_at_0_fps_is_refused_naming_step_11():
    [finding] = _findings(_events())
    assert finding.scene_id == "CO2-dashboard"
    assert finding.severity in BLOCKING_SEVERITIES
    assert "step 11" in finding.message
    # Its time in the scene: the take's 30.0 s less the trim start 25.6 s.
    assert "4.4-6.9 s of the scene" in finding.message
    for fix in ("scroll action", "already scrolled", "fps 60"):
        assert fix in finding.message


def test_a_capture_short_scroll_is_refused_too():
    events = _events()
    events[-1] = _wheel(11, 30.0, 32.5, 12.0, key="page_drew")
    assert len(_findings(events)) == 1


def test_a_scroll_the_page_drew_at_20_fps_or_more_is_no_finding():
    assert _findings(_events(drew=24.0)) == []


def test_a_brief_stall_is_no_finding():
    assert _findings(_events(seconds=0.3)) == []


def test_a_stalled_scroll_the_scene_trims_out_is_no_finding():
    assert _findings(_events(), trim=(0.0, 25.0)) == []


def test_only_scroll_and_wheel_steps_count():
    click = {"step": 3, "action": "click", "scrolls": [{"t": [1.0, 3.0], "paced": True, "page_limited": 2.0}]}
    assert scroll_pacing.stalled_scrolls([click]) == []
    scroll = {**click, "action": "scroll"}
    assert scroll_pacing.stalled_scrolls([scroll]) == [{"step": 3, "t": [1.0, 3.0], "drew": 2.0}]
    discrete = {
        "step": 4,
        "action": "wheel",
        "scrolls": [{"t": [1.0, 3.0], "paced": True, "page_limited": 2.0, "discrete": True}],
    }
    assert scroll_pacing.stalled_scrolls([discrete]) == []
