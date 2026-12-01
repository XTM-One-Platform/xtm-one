"""Issue #3253: a long-form film holds up to 150 scenes and lasts up to 45 minutes.

An end-to-end product film (an opening, a dozen product acts, an ending) runs 80 to 120 scenes and 20 to 30
minutes: it is one video, rendered as one MP4, never split.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.core.config import settings
from app.services.video_studio import projects, render_preflight, spec

_GIB = 1024**3


def _film(count: int) -> dict[str, Any]:
    return {
        "title": "Long-form film",
        "scenes": [{"id": f"act-{index}", "type": "title", "title": f"Act {index}"} for index in range(count)],
    }


def test_a_video_holds_150_scenes() -> None:
    assert spec.MAX_SCENES == 150
    raw = spec.validate_video_spec(_film(120))
    assert len(raw["scenes"]) == 120
    assert len(spec.parse_video_spec(_film(150)).scenes) == 150


def test_a_151st_scene_is_refused_on_create_and_on_insert() -> None:
    with pytest.raises(spec.VideoSpecError):
        spec.validate_video_spec(_film(151))
    full = spec.validate_video_spec(_film(150))
    with pytest.raises(spec.VideoSpecError, match="at most 150 scenes"):
        projects.apply_operations(full, [{"op": "insert_scene", "value": {"type": "title", "title": "One more"}}])
    # One short of the cap still takes one more.
    edited, _ = projects.apply_operations(
        spec.validate_video_spec(_film(149)), [{"op": "insert_scene", "value": {"type": "title", "title": "Last"}}]
    )
    assert len(edited["scenes"]) == 150


def test_a_video_may_last_45_minutes() -> None:
    assert settings.video_studio_max_video_seconds == 2700


class _Session:
    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("no database in this test")


def test_capabilities_report_a_draft_film_past_20_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def capacity() -> dict[str, Any]:
        # Copilot's worker: 8 CPUs, VIDEO_STUDIO_RENDER_MEMORY_MB=16384 for every quality.
        ceilings = {quality: 16 * _GIB for quality in ("draft", "standard", "high", "ultra")}
        return {"pages": 8, "cpus": 8, "memory_ceilings": ceilings}

    async def no_rates(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(render_preflight, "worker_capacity", capacity)
    monkeypatch.setattr(render_preflight, "rates_of", no_rates)
    limits = asyncio.run(render_preflight.limits(_Session()))
    for quality in ("draft", "standard", "high"):
        assert 1200 < limits[quality]["max_duration_s"] <= settings.video_studio_max_video_seconds, quality
