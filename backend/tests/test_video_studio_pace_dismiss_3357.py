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

"""A pace advisory its author dismisses, and long demo scenes kept whole (issue #3357)."""

from __future__ import annotations

from typing import Any

import pytest
from app.services.video_studio import pace, quality_dismiss, timeline
from app.services.video_studio.quality import ContentFacts, content_findings
from app.services.video_studio.spec import (VideoSpecError, authored_spec,
                                            parse_video_spec)

TAKES = [f"00000000-0000-0000-0000-00000000335{i}" for i in range(4)]


def _busy_take(take_id: str, seconds: float) -> timeline.TakeMedia:
    """A take acting all along: a click every second, so its screen is never still."""
    events = [
        {
            "step": i,
            "action": "click",
            "t0": i + 0.1,
            "ta": i + 0.5,
            "t1": i + 0.6,
            "ok": True,
            "box": {"x": 100, "y": 100, "w": 80, "h": 30},
        }
        for i in range(int(seconds))
    ]
    return timeline.TakeMedia(take_id, seconds + 1.2, 1600, 900, 2.0, 60, int((seconds + 1.2) * 60), events=events)


def _video(
    lengths: list[float],
    *,
    statements: int = 0,
    quality: dict[str, Any] | None = None,
    trim_end: dict[str, float] | None = None,
) -> dict[str, Any]:
    scenes: list[dict[str, Any]] = [
        {
            "id": f"r{i}",
            "type": "recording",
            "take_id": TAKES[i],
            **({"trim_end": trim_end[f"r{i}"]} if trim_end and f"r{i}" in trim_end else {}),
        }
        for i in range(len(lengths))
    ]
    scenes += [{"id": f"s{i}", "type": "statement", "lines": ["One idea."]} for i in range(statements)]
    raw: dict[str, Any] = {"title": "Demo", "freestyle": True, "scenes": scenes}
    if quality is not None:
        raw["quality"] = quality
    return authored_spec(raw)


def _pace_findings(authored: dict[str, Any], lengths: list[float]) -> list[tuple[str | None, str]]:
    takes = {TAKES[i]: _busy_take(TAKES[i], seconds) for i, seconds in enumerate(lengths)}
    spec = parse_video_spec(authored)
    plan = timeline.estimate_plan(spec, takes)
    facts = ContentFacts(takes=dict(takes), ready_takes=set(takes), narration=dict(plan.narration_spans))
    return [(f.scene_id, f.message) for f in content_findings(spec, plan.document, facts, authored) if f.kind == "pace"]


# ── 2. The longest scene follows the kind of video ────────────────────────


def test_a_demo_keeps_a_30_s_recording_and_a_non_demo_keeps_the_20_s_bound() -> None:
    # Mostly recordings: a product demo, 45 s.
    demo = _video([30.0, 10.0])
    assert pace.longest_scene_bound(parse_video_spec(demo)) == pace.DEMO_LONGEST_SCENE_SECONDS
    assert _pace_findings(demo, [30.0, 10.0]) == []
    # One recording among statements: the 20 s bound, the scene named.
    film = _video([30.0], statements=2)
    assert pace.longest_scene_bound(parse_video_spec(film)) == pace.LONGEST_SCENE_SECONDS
    [(scene_id, said)] = _pace_findings(film, [30.0])
    assert scene_id == "r0" and "over 20 s" in said


def test_the_spec_sets_its_own_longest_scene() -> None:
    authored = _video([30.0, 10.0], quality={"longest_scene_seconds": 25})
    assert pace.longest_scene_bound(parse_video_spec(authored)) == 25.0
    [(scene_id, said)] = _pace_findings(authored, [30.0, 10.0])
    assert scene_id == "r0" and "over 25 s" in said
    with pytest.raises(VideoSpecError):
        _video([30.0], quality={"longest_scene_seconds": 1})


# ── 3. A long recording is never told to split first ──────────────────────


def test_the_long_scene_advice_on_a_recording_does_not_lead_with_split() -> None:
    report = pace.PaceReport([pace.ScenePace("rec", 26.9), pace.ScenePace("card", 26.9)], recordings={"rec"})
    said = dict(report.flagged())
    assert not said["rec"].split(": ", 1)[1].startswith("split")
    assert "say less over it" in said["rec"] and "keep it as one take" in said["rec"]
    # A scene that is no recording keeps the split advice.
    assert "split it" in said["card"]


# ── 1. Dismiss an advisory ────────────────────────────────────────────────


def test_a_dismissed_pace_advisory_leaves_the_check_while_its_scene_is_unchanged() -> None:
    lengths = [30.0, 28.0]
    bound = {"longest_scene_seconds": 20}
    assert {sid for sid, _ in _pace_findings(_video(lengths, quality=bound), lengths)} == {"r0", "r1"}
    # Dismissed in the editor, then saved: signed with its scene.
    dismissed = quality_dismiss.stamp(
        _video(lengths, quality={**bound, "dismissed": [{"kind": "pace", "scene_id": "r0"}]}), None
    )
    [entry] = dismissed["quality"]["dismissed"]
    assert entry["signature"] == quality_dismiss.scene_signature(dismissed["scenes"][0])
    assert [sid for sid, _ in _pace_findings(dismissed, lengths)] == ["r1"]
    # The next save sends the stored spec back: still dismissed.
    again = quality_dismiss.stamp(authored_spec(dismissed), dismissed)
    assert again["quality"]["dismissed"] == dismissed["quality"]["dismissed"]
    assert [sid for sid, _ in _pace_findings(again, lengths)] == ["r1"]


def test_changing_the_dismissed_scene_brings_its_advisory_back() -> None:
    lengths = [30.0, 28.0]
    bound = {"longest_scene_seconds": 20}
    stored = quality_dismiss.stamp(
        _video(lengths, quality={**bound, "dismissed": [{"kind": "pace", "scene_id": "r0"}]}), None
    )
    # Its trim changed in the same save that carries the signed dismissal: the stored signature is kept.
    edited = authored_spec({**stored, "scenes": [{**stored["scenes"][0], "trim_end": 25.0}, stored["scenes"][1]]})
    resaved = quality_dismiss.stamp(edited, stored)
    assert resaved["quality"]["dismissed"][0]["signature"] == stored["quality"]["dismissed"][0]["signature"]
    assert {sid for sid, _ in _pace_findings(resaved, lengths)} == {"r0", "r1"}
    # A narration change too.
    narrated = authored_spec(
        {**stored, "scenes": [{**stored["scenes"][0], "narration": "A new line."}, stored["scenes"][1]]}
    )
    assert not quality_dismiss.Dismissed(quality_dismiss.stamp(narrated, stored)).hides("r0", "pace", "advisory")


def test_a_made_up_signature_is_never_trusted() -> None:
    lengths = [30.0]
    forged = _video(
        lengths, statements=2, quality={"dismissed": [{"kind": "pace", "scene_id": "r0", "signature": "0" * 16}]}
    )
    signed = quality_dismiss.stamp(forged, None)
    assert signed["quality"]["dismissed"][0]["signature"] == quality_dismiss.scene_signature(signed["scenes"][0])


def test_a_dense_or_overloaded_finding_is_never_dismissed() -> None:
    hidden = quality_dismiss.Dismissed(
        {"scenes": [{"id": "r0", "type": "recording"}], "quality": {"dismissed": [{"kind": "pace", "scene_id": "r0"}]}}
    )
    assert hidden.hides("r0", "pace", "advisory")
    assert not hidden.hides("r0", "pace", "dense") and not hidden.hides("r0", "pace", "overloaded")
    # The spec refuses a kind that is no advisory.
    for kind in ("text_overlap", "frozen_frame", "voice_fallback"):
        with pytest.raises(VideoSpecError):
            _video([10.0], quality={"dismissed": [{"kind": kind, "scene_id": "r0"}]})


def test_a_video_without_the_field_is_checked_as_before() -> None:
    authored = _video([30.0], statements=2)
    assert "quality" not in authored
    assert quality_dismiss.stamp(authored, None) is authored
    assert len(quality_dismiss.Dismissed(authored)) == 0
