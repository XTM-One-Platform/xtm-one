"""The application's own warning or error notice in a recording (issue #3390, slice 3).

A recording scene whose take left a ``DashboardNotice`` of variant ``error`` or
``warning`` visible is a blocking ``app_notice`` finding naming the step, its
time in the scene and the notice's box; a notice the scene trims out is none.
A browser profile with ``hide_app_notices`` hides them in every take: its
script gets the notices' ``data-notice-variant`` selectors in ``hide``.
"""

from __future__ import annotations

from app.services.browser_profiles.browser import browser_options
from app.services.browser_profiles.profiles import (clean_browser_options,
                                                    updated_browser_options)
from app.services.video_studio import app_notices, timeline
from app.services.video_studio.capture import _page_css
from app.services.video_studio.quality import ContentFacts, content_findings
from app.services.video_studio.render_checks import BLOCKING_SEVERITIES
from app.services.video_studio.spec import (TakeScript, authored_spec,
                                            parse_video_spec)

TAKE = "85171df7-0000-0000-0000-000000003391"
NOTICE = [{"variant": "warning", "x": 24.0, "y": 80.0, "w": 1200.0, "h": 56.0}]


def _events(notice_at: int | None = 4) -> list[dict]:
    events = [
        {"step": i, "action": "click", "t0": 1.0 + i * 2, "ta": 1.3 + i * 2, "t1": 1.4 + i * 2, "ok": True}
        for i in range(8)
    ]
    if notice_at is not None:
        events[notice_at]["notices"] = NOTICE
    return events


def _findings(events: list[dict], trim: tuple[float, float] = (5.0, 15.0)) -> list:
    take = timeline.TakeMedia(TAKE, 18.0, 1600, 900, 2.0, 30, 540, events=events)
    scene = {
        "id": "dashboard",
        "type": "recording",
        "take_id": TAKE,
        "trim_start": trim[0],
        "trim_end": trim[1],
        "idle": {"mode": "off"},
    }
    authored = authored_spec({"title": "Notice", "freestyle": True, "scenes": [scene]})
    spec = parse_video_spec(authored)
    plan = timeline.estimate_plan(spec, {TAKE: take})
    facts = ContentFacts(takes={TAKE: take}, ready_takes={TAKE}, narration=dict(plan.narration_spans))
    return [f for f in content_findings(spec, plan.document, facts, authored) if f.kind == "app_notice"]


def test_a_warning_notice_on_screen_is_refused_naming_its_step_and_box():
    [finding] = _findings(_events())
    assert finding.scene_id == "dashboard"
    assert finding.severity in BLOCKING_SEVERITIES
    assert "step 4" in finding.message
    # Step 4 shows at 9.3 s of the take, the next step starts at 11.0 s; the scene starts at 5.0 s.
    assert "4.3-6.0 s of the scene" in finding.message
    assert "warning notice at (24, 80) 1200x56" in finding.message
    assert "hide_app_notices" in finding.message


def test_a_take_without_notices_is_no_finding():
    assert _findings(_events(notice_at=None)) == []


def test_a_notice_the_scene_trims_out_is_no_finding():
    assert _findings(_events(notice_at=1), trim=(6.0, 15.0)) == []


def test_notices_record_keeps_only_warning_and_error_boxes():
    read = [
        {"variant": "warning", "x": 1, "y": 2, "w": 3, "h": 4},
        {"variant": "info", "x": 1, "y": 2, "w": 3, "h": 4},
        {"variant": "error", "x": 1, "y": 2, "w": None, "h": 4},
    ]
    assert app_notices.notices_record(read) == [{"variant": "warning", "x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0}]
    assert app_notices.notices_record([]) is None
    assert app_notices.notices_record(None) is None


def test_hide_app_notices_hides_the_notice_selectors_once():
    script = TakeScript(steps=[{"action": "wait", "seconds": 1}], hide=['[data-notice-variant="error"]'])
    hidden = app_notices.with_notices_hidden(script)
    assert hidden.hide == ['[data-notice-variant="error"]', '[data-notice-variant="warning"]']
    assert '[data-notice-variant="warning"]' in _page_css(hidden)
    assert app_notices.with_notices_hidden(hidden) is hidden


def test_the_profile_option_is_accepted_and_read():
    assert clean_browser_options({"hide_app_notices": "true"}) == {
        "locale": "en-US",
        "timezone": "UTC",
        "hide_app_notices": "true",
    }
    assert app_notices.hides_notices(browser_options({"hide_app_notices": "true"}))
    assert not app_notices.hides_notices(browser_options({}))
    assert not app_notices.hides_notices(browser_options({"hide_app_notices": ""}))


def test_updating_another_option_keeps_hide_app_notices():
    stored = {"locale": "en-US", "hide_app_notices": "true"}
    assert updated_browser_options(stored, {"locale": "fr-FR"}) == {"locale": "fr-FR", "hide_app_notices": "true"}
    assert updated_browser_options(stored, {"hide_app_notices": ""}) == {"locale": "en-US", "hide_app_notices": ""}
    cleared = clean_browser_options(updated_browser_options(stored, {"hide_app_notices": ""})) or {}
    assert cleared["locale"] == "en-US" and "hide_app_notices" not in cleared


def test_the_page_read_names_the_stable_selectors():
    for selector in app_notices.NOTICE_SELECTORS:
        assert selector.replace('"', '\\"') in app_notices.NOTICES_JS
