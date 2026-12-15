"""Video Studio guardrails, production retest of #3394 (issue #3390 reopened).

- forbidden content: a banner shown about a second at a scene's start, or right
  after a step, is read (the first and last second and the frame after each step
  are sampled); a banner word read with edge punctuation or one letter off still
  matches; the frames one save could not read are read in the background, and the
  render gate holds while any is unread;
- dead air: the save does not judge a narrated scene whose voice take was not
  measured (its answer would change with the voice cache, never with the scene),
  the voice take placed is read again until its check settles, and the drawn
  preview's checks carry the same ``dead_air`` finding as the save.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from app.services.video_studio import (forbidden_content, pace, render,
                                       render_checks, timeline, voice)
from app.services.video_studio.canvas_ocr import Word
from app.services.video_studio.quality import (FORBIDDEN_UNCHECKED,
                                               ContentFacts, content_findings,
                                               dead_air_unmeasured)
from app.services.video_studio.spec import authored_spec, parse_video_spec

TAKE = "00000000-0000-0000-0000-000000003391"


# ── Forbidden content: short appearances ─────────────────────────────────


def _covers(seconds: list[float], shown_from: float, shown_to: float) -> bool:
    return any(shown_from <= second <= shown_to for second in seconds)


def test_a_banner_shown_one_second_at_the_scene_start_is_read():
    # The retest's banner: on screen 0.5 s to 1.5 s of a 40 s scene.
    seconds = forbidden_content.sample_seconds(0.0, 40.0)
    assert _covers(seconds, 0.5, 1.5)
    assert _covers(seconds, 38.5, 39.5)


def test_a_trimmed_scene_reads_its_own_first_second():
    seconds = forbidden_content.sample_seconds(12.0, 30.0)
    assert _covers(seconds, 12.0, 13.0)
    assert min(seconds) > 12.0 and max(seconds) < 30.0


def test_the_frame_after_each_step_is_read():
    seconds = forbidden_content.sample_seconds(0.0, 40.0, steps=[17.0, 23.4])
    assert 17.3 in seconds and 23.7 in seconds
    # A step answering outside what the scene keeps is not read.
    assert 50.3 not in forbidden_content.sample_seconds(0.0, 40.0, steps=[50.0])


def test_the_step_frames_are_bounded():
    steps = [float(i) for i in range(1, 39)]
    seconds = forbidden_content.sample_seconds(0.0, 40.0, steps=steps)
    regular = forbidden_content.sample_seconds(0.0, 40.0)
    assert len(seconds) <= len(regular) + forbidden_content.MOST_STEP_FRAMES


def test_scene_moments_read_the_take_steps():
    events = [{"step": 0, "action": "click", "t0": 4.0, "t1": 4.5, "ok": True}]
    take = timeline.TakeMedia(TAKE, 20.0, 1600, 900, 2.0, 60, 750, events=events)
    authored = authored_spec(
        {
            "title": "Forbid",
            "freestyle": True,
            "scenes": [{"id": "s1", "type": "recording", "take_id": TAKE}],
            "quality": {"forbid": [{"text": "waiting for you", "reason": "internal"}]},
        }
    )
    spec = parse_video_spec(authored)
    moments = forbidden_content.scene_moments(spec, {TAKE: take})
    assert (TAKE, 4.8) in moments["s1"]


# ── Forbidden content: matching what OCR reads ───────────────────────────


def _words(*texts: str) -> list[Word]:
    return [Word(text, 10 + 60 * index, 20, 50, 12, 90.0) for index, text in enumerate(texts)]


@pytest.mark.parametrize(
    "read",
    [
        ("1", "integration", "is", "not", "working"),
        ("1", "integration", "is", "not", "working."),
        ("1", "Integratlon", "is", "not", "working"),
        ("1", "integration", "is", "not", "workinq"),
    ],
)
def test_a_multi_word_forbid_text_matches_the_banner_ocr_read(read):
    [(text, _reason, box)] = forbidden_content.text_hits(_words(*read), [("integration is not working", "r")])
    assert text == "integration is not working" and box[2] > 0


def test_a_short_word_is_never_matched_loosely():
    assert forbidden_content.text_hits(_words("is", "nat", "working"), [("is not working", "r")]) == []


def test_a_different_long_word_does_not_match():
    assert (
        forbidden_content.text_hits(_words("integrations", "are", "fine"), [("integration is not working", "r")]) == []
    )


# ── Forbidden content: a long film is read whole ────────────────────────


@pytest.mark.asyncio
async def test_read_later_reads_every_frame_in_the_background(monkeypatch):
    calls: list = []

    async def fake_read(spec, takes, files, *, most=forbidden_content.MOST_FRAMES_READ, scenes=None):
        calls.append(most)
        return forbidden_content.Reading()

    monkeypatch.setattr(forbidden_content, "read", fake_read)
    monkeypatch.setattr(forbidden_content, "scene_moments", lambda spec, takes: {"s1": [(TAKE, 1.0)]})
    assert forbidden_content.read_later(SimpleNamespace(), {}, {TAKE: "file"}) is True
    # A second save while the first read runs starts none.
    assert forbidden_content.read_later(SimpleNamespace(), {}, {TAKE: "file"}) is True
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert calls == [None]


def test_read_later_has_nothing_to_read_without_a_forbidden_text(monkeypatch):
    monkeypatch.setattr(forbidden_content, "scene_moments", lambda spec, takes: {})
    assert forbidden_content.read_later(SimpleNamespace(), {}, {}) is False


def test_the_render_gate_holds_while_forbidden_frames_are_unread():
    unchecked = (
        f"{FORBIDDEN_UNCHECKED}: frames not all read within the save's check",
        f"{FORBIDDEN_UNCHECKED} on scene `s3`: 4 of its 9 frames not read yet",
        "scene `s1` its insert legibility",
    )
    reasons = render_checks.unread_forbidden_reasons(unchecked)
    assert len(reasons) == 2
    assert all("forbidden_content, unread" in reason.message for reason in reasons)
    assert render_checks.unread_forbidden_reasons(("scene `s1` its insert legibility",)) == []


# ── Dead air: a deterministic lint ──────────────────────────────────────


def _plan(wait_seconds: float, narration: str | None, *, voice_on: bool = True):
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
    raw = {"title": "Dead air", "freestyle": True, "scenes": [scene]}
    if not voice_on:
        raw["voiceover"] = {"enabled": False}
    authored = authored_spec(raw)
    spec = parse_video_spec(authored)
    plan = timeline.estimate_plan(spec, {TAKE: take})
    return authored, spec, plan, take


def _dead_air(authored, spec, plan, take, spoken):
    facts = ContentFacts(takes={TAKE: take}, ready_takes={TAKE}, narration=dict(plan.narration_spans), spoken=spoken)
    return [f for f in content_findings(spec, plan.document, facts, authored) if f.kind == "dead_air"]


def test_a_narrated_scene_whose_voice_was_not_measured_is_not_judged_on_the_paced_estimate():
    authored, spec, plan, take = _plan(12.0, "Open the panel.")
    facts = ContentFacts(spoken={})
    assert dead_air_unmeasured(spec, facts) == ["s1"]
    # Repeated calls answer the same: no finding until the voice is measured, then the measured answer.
    assert [_dead_air(authored, spec, plan, take, {}) for _ in range(3)] == [[], [], []]
    measured = [_dead_air(authored, spec, plan, take, {"s1": 1.5}) for _ in range(3)]
    assert all(len(found) == 1 for found in measured)
    assert len({found[0].message for found in measured}) == 1


def test_a_silent_scene_is_judged_whatever_the_voice_cache_says():
    authored, spec, plan, take = _plan(6.0, None)
    assert dead_air_unmeasured(spec, ContentFacts(spoken={})) == []
    assert len(_dead_air(authored, spec, plan, take, {})) == 1


@pytest.mark.asyncio
async def test_a_take_placed_before_its_check_settles_is_read_again(monkeypatch):
    from app.services.video_studio import voice_check

    records = iter([None, {"status": voice_check.PASSED, "placed": "voice/abc.take-1.wav"}])

    async def load_record(digest):
        return next(records)

    monkeypatch.setattr(voice_check, "load_record", load_record)
    monkeypatch.setattr(voice_check, "failed", lambda record: False)
    voice._PLACED.pop("abc", None)
    assert await voice.placed("abc") == voice.object_name("abc")
    # Not kept: the next call reads the settled check and plays its take.
    assert await voice.placed("abc") == "voice/abc.take-1.wav"
    assert await voice.placed("abc") == "voice/abc.take-1.wav"
    voice._PLACED.pop("abc", None)


# ── Dead air: the drawn preview ─────────────────────────────────────────


def test_the_drawn_preview_carries_the_dead_air_finding():
    _authored, spec, plan, take = _plan(6.0, None)
    media = SimpleNamespace(plan=SimpleNamespace(takes={TAKE: take}))
    [finding] = render.dead_air_findings(plan, media, spec)
    assert finding.kind == render_checks.DEAD_AIR and finding.severity == render_checks.FAIL
    assert finding.scene_id == "s1" and finding.end > finding.at
    assert "narration_cues" in render_checks.finding_fix(finding.as_dict())
    # Timed in the preview's own MP4.
    [shifted] = render.dead_air_findings(plan, media, spec, offset=0.5)
    assert shifted.at == pytest.approx(max(0.0, finding.at - 0.5))


def test_the_drawn_preview_of_another_scene_carries_none_of_it():
    _authored, spec, plan, take = _plan(6.0, None)
    media = SimpleNamespace(plan=SimpleNamespace(takes={TAKE: take}))
    assert render.dead_air_findings(plan, media, spec, scene_id="other") == []


def test_the_drawn_preview_says_no_dead_air_when_the_voice_covers_it():
    _authored, spec, plan, take = _plan(6.0, " ".join(["word"] * 30))
    media = SimpleNamespace(plan=SimpleNamespace(takes={TAKE: take}))
    assert render.dead_air_findings(plan, media, spec) == []


def test_a_plan_it_cannot_read_has_no_finding():
    assert render.dead_air_findings(SimpleNamespace(document=None), None, None) == []


def test_pace_dead_air_threshold_is_the_one_the_save_uses():
    assert pace.DEAD_AIR_SECONDS == 2.0
