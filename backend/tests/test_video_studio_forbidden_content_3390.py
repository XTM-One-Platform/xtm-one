"""Per-video forbidden content (issue #3390, slice 4).

``spec.quality.forbid`` lists what the author removed: a ``text`` read by OCR on
each recording scene's frames, a ``selector`` hidden in every take recorded for
the video. A scene showing a forbidden text, or playing a take that did not
hide a forbidden selector, is a blocking ``forbidden_content`` finding.
"""

from __future__ import annotations

import pytest
from app.services.video_studio import forbidden_content, timeline
from app.services.video_studio.canvas_ocr import Word
from app.services.video_studio.quality import ContentFacts, content_findings
from app.services.video_studio.render_checks import BLOCKING_SEVERITIES
from app.services.video_studio.spec import (VideoSpecError, authored_spec,
                                            parse_video_spec)

TAKE = "85171df7-0000-0000-0000-000000003392"


def _spec(forbid: list[dict], trim: tuple[float, float] = (2.0, 14.0)):
    scene = {
        "id": "alerts",
        "type": "recording",
        "take_id": TAKE,
        "trim_start": trim[0],
        "trim_end": trim[1],
        "idle": {"mode": "off"},
    }
    authored = authored_spec({"title": "Forbid", "freestyle": True, "scenes": [scene], "quality": {"forbid": forbid}})
    return authored, parse_video_spec(authored)


def _findings(forbid: list[dict], *, hides: list[str] | None = None, hits: list | None = None) -> list:
    events = [{"step": i, "action": "click", "t0": 1.0 + i * 2, "t1": 1.4 + i * 2, "ok": True} for i in range(7)]
    take = timeline.TakeMedia(TAKE, 16.0, 1600, 900, 2.0, 30, 480, events=events)
    authored, spec = _spec(forbid)
    plan = timeline.estimate_plan(spec, {TAKE: take})
    facts = ContentFacts(takes={TAKE: take}, ready_takes={TAKE}, narration=dict(plan.narration_spans))
    facts.take_hides = {TAKE: list(hides or [])}
    facts.forbidden = forbidden_content.Reading(hits=list(hits or []))
    return [f for f in content_findings(spec, plan.document, facts, authored) if f.kind == "forbidden_content"]


def test_an_entry_names_a_text_or_a_selector_never_both_nor_none():
    with pytest.raises(VideoSpecError):
        _spec([{"text": "Critical finding", "selector": ".x", "reason": "r"}])
    with pytest.raises(VideoSpecError):
        _spec([{"reason": "r"}])
    _authored, spec = _spec([{"text": "Critical finding", "reason": "internal alert"}])
    assert spec.quality.forbid[0].text == "Critical finding"


def test_a_forbidden_text_read_on_a_frame_is_refused_with_its_time_and_box():
    hit = forbidden_content.Hit("alerts", "internal alert", text="Critical finding", at=6.5, box=(120, 80, 300, 24))
    [finding] = _findings([{"text": "Critical finding", "reason": "internal alert"}], hits=[hit])
    assert finding.severity in BLOCKING_SEVERITIES
    assert '"Critical finding" at 4.5 s of the scene' in finding.message
    assert "(120, 80) 300x24" in finding.message
    assert "internal alert" in finding.message


def test_no_hit_and_every_selector_hidden_is_clean():
    forbid = [{"text": "Critical finding", "reason": "r"}, {"selector": "[data-notice-variant]", "reason": "banner"}]
    assert _findings(forbid, hides=["[data-notice-variant]"]) == []


def test_a_take_that_did_not_hide_a_forbidden_selector_is_refused():
    [finding] = _findings([{"selector": "[data-notice-variant]", "reason": "banner"}], hides=[".cookie"])
    assert finding.severity in BLOCKING_SEVERITIES
    assert "selector `[data-notice-variant]` not hidden" in finding.message
    assert "video_id" in finding.message


def test_a_selector_limited_to_other_scenes_does_not_hold_here():
    assert _findings([{"selector": ".x", "scenes": ["other"], "reason": "r"}]) == []


def test_text_hits_match_a_run_of_words_case_and_spacing_normalised():
    words = [
        Word("A", 10, 10, 10, 12, 90.0),
        Word("CRITICAL", 30, 10, 60, 12, 90.0),
        Word("finding", 95, 11, 50, 12, 90.0),
        Word("here", 150, 10, 30, 12, 90.0),
    ]
    [(text, reason, box)] = forbidden_content.text_hits(words, [("critical  Finding", "r"), ("absent words", "r")])
    assert (text, reason) == ("critical  Finding", "r")
    assert box == (30, 10, 115, 13)


def test_sample_seconds_spread_over_the_kept_span_and_are_bounded():
    # The spread frames, plus the scene's first and last second (#3390 reopened).
    edges = 2 * len(forbidden_content.EDGE_SECONDS)
    seconds = forbidden_content.sample_seconds(2.0, 14.0)
    assert len(seconds) <= forbidden_content.MOST_FRAMES_PER_SCENE + edges
    assert all(2.0 < at < 14.0 for at in seconds)
    assert len(forbidden_content.sample_seconds(0.0, 600.0)) == forbidden_content.MOST_FRAMES_PER_SCENE + edges


def test_scene_moments_cover_only_scenes_a_text_holds_on():
    _authored, spec = _spec([{"text": "Critical finding", "scenes": ["alerts"], "reason": "r"}])
    take = timeline.TakeMedia(TAKE, 16.0, 1600, 900, 2.0, 30, 480, events=[])
    assert set(forbidden_content.scene_moments(spec, {TAKE: take})) == {"alerts"}
    _authored, spec = _spec([{"selector": ".x", "reason": "r"}])
    assert forbidden_content.scene_moments(spec, {TAKE: take}) == {}


@pytest.mark.asyncio
async def test_without_an_ocr_engine_the_scenes_are_said_unread_never_clean(monkeypatch):
    from app.services.video_studio import canvas_ocr

    monkeypatch.setattr(canvas_ocr, "available", lambda: False)
    _authored, spec = _spec([{"text": "Critical finding", "reason": "r"}])
    take = timeline.TakeMedia(TAKE, 16.0, 1600, 900, 2.0, 30, 480, events=[])
    reading = await forbidden_content.read(spec, {TAKE: take}, {TAKE: "file"})
    assert reading.hits == []
    assert reading.unread and "alerts" in reading.unread[0]


def test_selectors_for_lists_each_once():
    _authored, spec = _spec(
        [
            {"selector": ".a", "reason": "r"},
            {"selector": ".a", "scenes": ["alerts"], "reason": "r"},
            {"text": "xy", "reason": "r"},
        ]
    )
    assert forbidden_content.selectors_for(spec) == [".a"]
