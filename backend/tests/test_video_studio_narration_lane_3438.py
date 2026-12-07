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

"""The editor's narration lane reads each cue where the render lays it, at its length in the spoken take (#3438)."""

from __future__ import annotations

import pytest

from app.services.video_studio import preview, timeline, voice
from app.services.video_studio.spec import VideoSpec, parse_video_spec

TAKE = "0f3c4a55-8a5b-4d2e-9a3a-2b1b4c5d6e7f"


def _take() -> timeline.TakeMedia:
    events = [
        {"step": step, "action": "click", "label": f"Page {step}", "t0": at - 0.5, "ta": at, "t1": at + 0.3, "ok": True}
        for step, at in enumerate((4.0, 20.0, 38.0, 55.0))
    ]
    return timeline.TakeMedia(TAKE, 70.0, 1600, 900, 1.0, 30, 2100, events=events)


def _spec() -> VideoSpec:
    return parse_video_spec(
        {
            "title": "Cues",
            "voiceover": {"enabled": False},
            "scenes": [
                {
                    "id": "rec",
                    "type": "recording",
                    "take_id": TAKE,
                    "idle": {"mode": "off"},
                    "narration_cues": [
                        {"text": "Every signal starts here.", "at_step": 0},
                        {"text": "Alerts gather what needs a look.", "at_step": 1},
                        {"text": "Triggers decide what happens next.", "at_step": 2},
                        {"text": "Reports close the loop.", "at_step": 3},
                    ],
                }
            ],
        }
    )


def test_a_spoken_line_said_in_cues_plans_each_cue_at_its_measured_length() -> None:
    measured = preview._voice_media({"seconds": 14.0, "cues": (5.0, 3.0, 4.0, 2.0)})
    assert measured == timeline.VoiceMedia(14.0, (5.0, 3.0, 4.0, 2.0))
    assert preview._voice_media({"seconds": 14.0}) == timeline.VoiceMedia(14.0, None)
    plan = timeline.estimate_plan(_spec(), {TAKE: _take()}, voices={"rec": measured})
    assert [round(c.end - c.start, 3) for c in plan.narration_cues["rec"]] == [5.0, 3.0, 4.0, 2.0]


def test_a_spoken_length_alone_still_plans_as_before() -> None:
    by_seconds = timeline.estimate_plan(_spec(), {TAKE: _take()}, voices={"rec": 14.0})
    by_media = timeline.estimate_plan(_spec(), {TAKE: _take()}, voices={"rec": timeline.VoiceMedia(14.0)})
    assert [(c.start, c.end) for c in by_seconds.narration_cues["rec"]] == [
        (c.start, c.end) for c in by_media.narration_cues["rec"]
    ]


@pytest.mark.asyncio
async def test_cue_lengths_are_measured_once_per_take(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def _placed(digest: str) -> str:
        return f"take-{digest}"

    async def _fetch(name: str, out_path: str) -> bool:
        calls.append(name)
        return True

    monkeypatch.setattr(voice, "placed", _placed)
    monkeypatch.setattr(voice, "fetch", _fetch)
    monkeypatch.setattr(
        "app.services.video_studio.narration_cues.cue_spans",
        lambda path, texts: [(float(k), float(k) + 0.5, float(k + 1)) for k in range(len(texts))],
    )
    voice._CUE_BOUNDS.clear()
    assert await voice.spoken_cue_lengths("d1", ["a", "b"]) == (1.0, 1.0)
    assert await voice.spoken_cue_bounds("d1", ["a", "b"]) == ((0.0, 1.0), (1.0, 2.0))
    assert calls == ["take-d1"]


@pytest.mark.asyncio
async def test_a_take_not_in_the_cache_has_no_cue_lengths(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _placed(digest: str) -> str:
        return "gone"

    async def _fetch(name: str, out_path: str) -> bool:
        return False

    monkeypatch.setattr(voice, "placed", _placed)
    monkeypatch.setattr(voice, "fetch", _fetch)
    voice._CUE_BOUNDS.clear()
    assert await voice.spoken_cue_lengths("d2", ["a"]) is None
