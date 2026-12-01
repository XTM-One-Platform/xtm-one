"""A click that opens a page settling within 2.5 s is navigation between screens, not a page left loading.

Every navigation of a single-page app shows a brief load after the click on a menu link or a tab. Read as "a click
opened a page that settled at T", a recording scene that moved between screens was refused ``scene_loading_span``
for it, which pushed demos into one static scene per screen. Proven here on the stored action log alone:

* :func:`page_settle.loading_spans` marks a click's span, and the spans its wait logged, ``navigation`` when the page
  settled within :data:`page_settle.NAVIGATION_SETTLE_SECONDS` of the click;
* a scene that plays the click and the settled page saves with no ``scene_loading_span``;
* a scene whose ``trim_start`` lands inside the load (on the skeleton) is still flagged, a load past 2.5 s is still
  flagged, a ``goto`` or a wait that gave up is never navigation, and a later hold on a skeleton is still flagged.
"""

from __future__ import annotations

from app.services.video_studio import page_settle, quality, spec, timeline

TAKE_ID = "00000000-0000-4000-8000-0000000d0eab"
SKELETON = "span.MuiSkeleton-root (animating)"


def _menu(settled_at: float = 3.1, *, gave_up: bool = False, action: str = "click") -> list[dict]:
    settled: dict = {"at": None, "waited": 2.0, "seconds": 0.5} if gave_up else {"at": settled_at, "seconds": 0.5}
    return [
        {"step": 0, "action": "goto", "t0": 0.0, "ta": 0.0, "t1": 1.0, "url": "https://app/dashboard"},
        {"step": 1, "action": "pause", "t0": 1.0, "ta": 1.0, "t1": 1.6},
        {
            "step": 2,
            "action": action,
            "label": "Reports",
            "t0": 1.6,
            "ta": 1.8,
            "t1": 1.9,
            "url": "https://app/reports",
            "url_before": "https://app/dashboard",
        },
        {
            "step": 3,
            "action": "wait",
            "t0": 1.9,
            "ta": 1.9,
            "t1": max(settled_at, 3.9) + 0.1,
            "until_settled": True,
            "settled": settled,
            "loading": [[1.9, 2.6, [SKELETON]]],
        },
        {"step": 4, "action": "pause", "t0": 5.0, "ta": 5.0, "t1": 8.0},
    ]


def _findings(events: list[dict], scene: dict | None = None) -> list:
    authored = spec.validate_video_spec(
        {
            "title": "Navigation",
            "freestyle": True,
            "scenes": [
                {"id": "demo", "type": "recording", "take_id": TAKE_ID, "idle": {"mode": "off"}, **(scene or {})}
            ],
        }
    )
    parsed = spec.parse_video_spec(authored)
    document = timeline.estimate_plan(parsed, {}, {}).document
    take = timeline.TakeMedia(TAKE_ID, 8.0, 1600, 900, 1.0, 60, 480, events=events, captured_frames=480)
    found = quality.content_findings(parsed, document, quality.ContentFacts(takes={TAKE_ID: take}), authored)
    return [f for f in found if f.kind == "scene_loading_span"]


def test_a_click_settling_within_the_budget_is_marked_navigation():
    spans = page_settle.loading_spans(_menu())
    assert [(s.start, s.end, s.navigation) for s in spans] == [(1.8, 3.1, True), (1.9, 2.6, True)]
    slow = page_settle.loading_spans(_menu(4.4))
    assert [s.navigation for s in slow] == [False, False]


def test_a_scene_moving_between_screens_saves_clean():
    assert _findings(_menu()) == []
    assert _findings(_menu(), {"trim_start": 0.5}) == []
    assert _findings(_menu(4.3)) == []  # 2.5 s after the click: still navigation
    assert _findings(_menu(), {"trim_start": 0.5, "idle": {"mode": "cut"}}) == []


def test_a_scene_starting_on_the_skeleton_is_still_flagged():
    [finding] = _findings(_menu(), {"trim_start": 2.2})
    assert finding.severity == "dense"
    assert "step 2 (click) opened a page that settled at 3.1 s" in finding.message


def test_a_scene_ending_inside_the_load_is_still_flagged():
    [finding] = _findings(_menu(), {"trim_end": 2.8})
    assert finding.severity == "dense"


def test_a_load_past_the_budget_is_still_flagged():
    [finding] = _findings(_menu(4.5))
    assert finding.severity == "dense"
    assert "settled at 4.5 s" in finding.message


def test_a_wait_that_gave_up_is_never_navigation():
    spans = page_settle.loading_spans(_menu(gave_up=True))
    assert spans and not any(s.navigation for s in spans)
    assert len(_findings(_menu(gave_up=True))) == 1


def test_a_later_hold_on_a_skeleton_is_still_flagged():
    events = _menu()
    events[4] = {**events[4], "loading": [[5.0, 6.0, ["span.MuiSkeleton-root"]]]}
    [finding] = _findings(events)
    assert "step 4 (pause) showed span.MuiSkeleton-root (5.0-6.0 s)" in finding.message
    assert "opened a page" not in finding.message
