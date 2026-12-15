"""A whole render failed after its frames were encoded is resumable from the stage it failed in (#3856).

* a failure in any post-frame stage (music, frozen-picture watch, hearing, mixing, mux, store) with the encoded
  video stored marks the row resumable, names the stage and says a relaunch resumes from it;
* one failed before its encode (nothing stored past the segments) is not marked: a relaunch takes its segments;
* a resumable failure keeps what it stored when its attempt ends: the sweeps and a relaunch read the mark;
* the relaunch of the same revision and quality brings it back first, saying "resumed from <stage>, frames kept".
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from app.models.video_studio import JOB_FAILED, JOB_READY, VideoRender
from app.services.video_studio import (jobs, projects, render_process,
                                       render_segments)
from sqlalchemy.dialects import postgresql

POST_FRAME_STAGES = (
    "Preparing the music",
    "Watching for a frozen picture",
    "Hearing the narrations back",
    "Mixing the sound",
    "Joining sound and picture",
    "Storing the video",
)


def _ended(stage: str, progress: int = 93) -> render_process.RenderExit:
    return render_process.RenderExit(kind="stalled", progress=progress, stage=stage)


@pytest.mark.parametrize("stage", POST_FRAME_STAGES)
def test_a_failure_in_each_post_frame_stage_is_resumable_from_it(monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    async def stored(_render_id: str) -> bool:
        return True

    monkeypatch.setattr(render_segments, "encoded_kept", stored)
    resumable = asyncio.run(render_process.resumable_failure("r", _ended(stage)))
    assert resumable == {render_process.RESUMABLE_KEY: True, "stage": stage, "progress": 93}
    assert f"resumes from {stage}, never drawn again" in render_process.resumed_words(resumable)


def test_a_failure_before_the_encode_is_not_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(_render_id: str) -> bool:
        return False

    monkeypatch.setattr(render_segments, "encoded_kept", nothing)
    assert asyncio.run(render_process.resumable_failure("r", _ended("Drawing frames (40%)", 40))) is None


def test_an_unreadable_store_is_not_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(_render_id: str) -> bool:
        raise OSError("store down")

    monkeypatch.setattr(render_segments, "encoded_kept", down)
    assert asyncio.run(render_process.resumable_failure("r", _ended("Mixing the sound"))) is None


def test_the_encoded_record_is_what_says_the_frames_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    records: dict[str, dict[str, str]] = {
        "present": {"digest": "d" * 64, "video": "video.mp4"},
        "partial": {"digest": "d" * 64},
    }

    async def read(name: str) -> dict[str, str] | None:
        return next((value for key, value in records.items() if f"/{key}/" in name), None)

    monkeypatch.setattr(render_segments, "_read_json", read)
    monkeypatch.setattr(render_segments, "encoded_of", lambda render_id, name: f"encoded/{render_id}/{name}")
    assert asyncio.run(render_segments.encoded_kept("present")) is True
    assert asyncio.run(render_segments.encoded_kept("partial")) is False
    assert asyncio.run(render_segments.encoded_kept("absent")) is False


def test_a_resumable_failure_keeps_its_stored_work_at_the_end_of_its_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = {
        "resumable": SimpleNamespace(
            status=JOB_FAILED, failure={render_process.RESUMABLE_KEY: True, "stage": "Mixing the sound"}
        ),
        "failed": SimpleNamespace(status=JOB_FAILED, failure={"cause": "stall"}),
        "ready": SimpleNamespace(status=JOB_READY, failure={render_process.RESUMABLE_KEY: True}),
    }

    async def load(_kind: str, render_id: str) -> Any:
        return rows.get(render_id)

    monkeypatch.setattr(jobs, "load", load)
    assert asyncio.run(render_process.kept_for_relaunch("resumable")) is True
    assert asyncio.run(render_process.kept_for_relaunch("failed")) is False
    assert asyncio.run(render_process.kept_for_relaunch("ready")) is False
    assert asyncio.run(render_process.kept_for_relaunch("gone")) is False


def test_a_relaunch_says_where_it_resumes_from() -> None:
    resumable = SimpleNamespace(failure={jobs.RESUMABLE_FAILURE_KEY: True, "stage": "Mixing the sound"}, progress=93)
    said = projects.relaunch_stage(cast(VideoRender, resumable))
    assert said == "Queued again first: resumed from Mixing the sound, frames kept"
    unresumed = SimpleNamespace(failure=None, progress=40)
    said = projects.relaunch_stage(cast(VideoRender, unresumed))
    assert said == "Queued again first: resumes from the segments it kept at 40%"


def test_a_resumable_failure_is_relaunchable_as_the_same_job() -> None:
    condition: Any = jobs.relaunchable()
    clause: Any = condition.compile(dialect=cast(Any, postgresql).dialect())
    text, params = str(clause), set(map(str, clause.params.values()))
    # Either branch brings it back: no worker resumed it, or it failed past its frames.
    assert " OR " in text and "video_renders.failure" in text
    assert {jobs.UNRESUMED_KEY, jobs.RESUMABLE_FAILURE_KEY} <= params
    assert jobs.RESUMABLE_FAILURE_KEY == render_process.RESUMABLE_KEY == "resumable"
