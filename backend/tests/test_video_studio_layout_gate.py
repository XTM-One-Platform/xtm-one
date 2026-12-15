"""The voice-over is laid out before a frame is drawn (issue #3470).

A render that drew every frame then failed at the mix on two narrations overlapping by 50 ms: the lay-out is known
from the plan before the draw. The render gate (``render_checks.gate``) and a scene preview (``start_scene_preview``)
lay it out first: an overlap of 100 ms or less is absorbed at the mix (``stitch.lay_out``), a longer one refuses the
start, naming both scenes.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from app.services.video_studio import preview, projects, render_checks
from app.services.video_studio import spec as spec_module
from app.services.video_studio import timeline


def test_an_overlap_past_100_ms_is_a_reason_naming_both_scenes():
    reasons = render_checks.layout_reasons({"a": (0.0, 4.0), "b": (3.0, 6.0), "c": (6.5, 8.0)})
    assert [(r.code, r.scene_id) for r in reasons] == [(render_checks.NARRATION_OVERLAP, "b")]
    assert "Scene b's narration starts at 3.000 s, 1000 ms before scene a's ends" in reasons[0].message
    assert "lengthen scene a" in reasons[0].message


def test_an_overlap_of_100_ms_or_less_refuses_nothing():
    assert render_checks.layout_reasons({"a": (0.0, 4.0), "b": (3.95, 6.0)}) == []
    assert render_checks.layout_reasons({"a": (0.0, 4.0), "b": (3.9, 6.0)}) == []


def test_absorbed_overlaps_carry_forward_as_the_stem_lays_them():
    # 50 ms then 100 ms pass pair by pair, but b is laid at 4.0 s and ends at 6.05 s: c overlaps it by 150 ms.
    spans = {"a": (0.0, 4.0), "b": (3.95, 6.0), "c": (5.9, 8.0)}
    reasons = render_checks.layout_reasons(spans)
    assert [r.scene_id for r in reasons] == ["c"]
    assert "150 ms" in reasons[0].message and "scene b" in reasons[0].message
    assert [r.scene_id for r in render_checks.layout_reasons(spans, scene_id="c")] == ["c"]
    assert render_checks.layout_reasons(spans, scene_id="a") == []


def test_a_cued_take_is_laid_with_the_samples_around_its_words():
    # Cued take of 4.3 s whose cues hold 3.9 s: the stem lays the 0.4 s around the words too, so a ends at 4.4 s.
    voices = {"a": timeline.VoiceMedia(4.3, cues=(2.0, 1.9)), "b": timeline.VoiceMedia(2.0)}
    spans = render_checks.laid_spans({"a": (0.1, 4.0), "b": (4.05, 6.0)}, voices)
    assert {sid: (round(a, 6), round(b, 6)) for sid, (a, b) in spans.items()} == {"a": (0.1, 4.4), "b": (4.05, 6.0)}
    assert [r.scene_id for r in render_checks.layout_reasons(spans)] == ["b"]
    assert render_checks.laid_spans({"a": (0.0, 4.0)}, {"a": timeline.VoiceMedia(4.0)}) == {"a": (0.0, 4.0)}


def test_a_preview_judges_its_own_scene_against_its_neighbours():
    spans = {"a": (0.0, 4.0), "b": (3.0, 6.0), "c": (7.0, 9.0), "d": (8.0, 10.0)}
    assert [r.scene_id for r in render_checks.layout_reasons(spans)] == ["b", "d"]
    assert [r.scene_id for r in render_checks.layout_reasons(spans, scene_id="a")] == ["b"]
    assert [r.scene_id for r in render_checks.layout_reasons(spans, scene_id="c")] == ["d"]


def _wired(monkeypatch, spans, *, voice_on=True):
    said: dict = {}

    def parse(_effective):
        said_scene = SimpleNamespace(narration="Said.")
        return SimpleNamespace(voiceover=SimpleNamespace(enabled=voice_on), scenes=[said_scene, said_scene])

    async def spoken(_db, _spec, _user):
        return {"a": timeline.VoiceMedia(duration=4.0, cues=(1.5, 2.5))}

    async def estimate(_db, _effective, *, voices=None, beats=None):
        said["voices"] = voices
        return SimpleNamespace(narration_spans=spans)

    monkeypatch.setattr(spec_module, "parse_video_spec", parse)
    monkeypatch.setattr(preview, "spoken_voices", spoken)
    monkeypatch.setattr(projects, "estimate", estimate)
    return said


def test_a_one_second_overlap_is_refused_at_pre_flight_in_seconds(monkeypatch):
    said = _wired(monkeypatch, {"V4": (840.0, 847.869), "V5": (846.869, 850.0)})
    began = time.monotonic()
    reasons = asyncio.run(render_checks.layout_gate(None, {}, SimpleNamespace(id="u")))
    assert time.monotonic() - began < 10
    assert [(r.code, r.scene_id) for r in reasons] == [(render_checks.NARRATION_OVERLAP, "V5")]
    assert "scene V4" in reasons[0].message
    # Planned at the takes as the render places them: a cued take keeps its measured cue lengths, not its total.
    assert said["voices"] == {"a": timeline.VoiceMedia(duration=4.0, cues=(1.5, 2.5))}


def test_a_50_ms_overlap_renders(monkeypatch):
    _wired(monkeypatch, {"V4": (840.0, 846.869), "V5": (846.819, 850.0)})
    assert asyncio.run(render_checks.layout_gate(None, {}, SimpleNamespace(id="u"))) == []


def test_no_voice_over_or_no_plan_refuses_nothing(monkeypatch):
    _wired(monkeypatch, {"a": (0.0, 4.0), "b": (1.0, 6.0)}, voice_on=False)
    assert asyncio.run(render_checks.layout_gate(None, {}, SimpleNamespace(id="u"))) == []

    async def broken(*_a, **_k):
        raise RuntimeError("no take")

    _wired(monkeypatch, {})
    monkeypatch.setattr(projects, "estimate", broken)
    assert asyncio.run(render_checks.layout_gate(None, {}, SimpleNamespace(id="u"))) == []
