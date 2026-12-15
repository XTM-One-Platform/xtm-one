"""A take a stopped worker left says it was relaunched, and after what (#3452).

The take adapter reads what the take resumes after (``resumed_after``: ``after a deploy (a -> b)``) before its
hold ends and hands it to the recording lane's slot (``Slot.resumed``); ``runners.run_take`` then says it in the
take's first stage and in its notes, whether it is recorded again from its script or finished from its keyframes.
A take no worker left says nothing of the kind.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.models.video_studio import JOB_PENDING, VideoTake
from app.services.orchestration_adapters import video_studio as adapters
from app.services.video_studio import (jobs, recording_lane, runners, spec,
                                       take_repair, take_state)
from app.services.video_studio.spec import validate_take_script

AFTER_DEPLOY = "after a deploy (1.0.1 -> 1.0.2)"


def test_a_take_finished_from_its_keyframes_says_what_it_was_relaunched_after() -> None:
    said = runners.resumed_note(AFTER_DEPLOY)
    assert said.startswith(f"Relaunched {AFTER_DEPLOY}: resumed at its passes")


def test_a_take_without_its_relaunch_known_keeps_the_former_note() -> None:
    assert runners.resumed_note(None) == runners.TAKE_RESUMED_NOTE


def test_a_take_recorded_again_after_a_stopped_worker_says_so() -> None:
    said = runners.recorded_again_note("after its worker restarted (version 1.0.2)")
    assert said == runners.TAKE_RECORDED_AGAIN_NOTE.format(after="after its worker restarted (version 1.0.2)")
    assert said is not None and "no action needed" in said
    assert runners.recorded_again_note(None) is None


def test_the_slot_carries_no_relaunch_by_default() -> None:
    assert recording_lane.Slot("w1", uuid.uuid4()).resumed is None


def test_the_take_adapter_hands_the_slot_what_the_take_resumes_after(monkeypatch: pytest.MonkeyPatch) -> None:
    slots: list[Any] = []

    async def run(self: Any, job_id: str, cancel_event: Any, *, lane: Any = None) -> Any:
        slots.append(lane)
        return SimpleNamespace(kind="done", error=None, lane=None)

    async def commit() -> None:
        return None

    monkeypatch.setattr(adapters.VideoTakeAdapter, "_run", run)
    monkeypatch.setattr(adapters, "resumed_after", lambda _execution: AFTER_DEPLOY)
    monkeypatch.setattr(adapters, "_ended", lambda *_args: None)
    monkeypatch.setattr(adapters, "_result", lambda outcome: outcome)
    monkeypatch.setattr(adapters, "relaunched_take", lambda _execution: False)
    ctx: Any = SimpleNamespace(
        db=SimpleNamespace(commit=commit), worker_id="worker-2", stopping=None, cancel_event=None
    )
    execution: Any = SimpleNamespace(id=uuid.uuid4(), payload={"take_id": str(uuid.uuid4())}, adapter_state=None)
    asyncio.run(adapters.VideoTakeAdapter().execute(ctx, execution))
    (slot,) = slots
    assert slot.resumed == AFTER_DEPLOY


def _wait(**kw: Any) -> recording_lane.Wait:
    from datetime import UTC, datetime

    return recording_lane.Wait(
        since=datetime.now(UTC),
        worker="worker-1",
        beside=recording_lane.Load(),
        fps=21.0,
        size=(3200, 1800),
        wanted=60.0,
        **kw,
    )


def test_a_wait_keeps_what_the_take_resumes_after_through_its_payload() -> None:
    kept = recording_lane.Wait.of(_wait(resumed=AFTER_DEPLOY).as_dict())
    assert kept is not None and kept.resumed == AFTER_DEPLOY
    plain = recording_lane.Wait.of(_wait().as_dict())
    assert plain is not None and plain.resumed is None
    assert "resumed" not in _wait().as_dict()


def test_a_relaunched_take_short_of_its_fps_waits_with_what_it_resumes_after() -> None:
    from datetime import UTC, datetime

    plan = SimpleNamespace(measured={"fps": 21.0, "size": (3200, 1800)}, beside=None)
    first = recording_lane.Slot("worker-1", uuid.uuid4(), resumed=AFTER_DEPLOY).waiting(plan, 60.0, datetime.now(UTC))
    assert first.resumed == AFTER_DEPLOY
    # Claimed again from its wait, its slot carries no relaunch of its own: the wait's is kept.
    again = recording_lane.Slot("worker-1", uuid.uuid4(), waited=first).waiting(plan, 60.0, datetime.now(UTC))
    assert again.resumed == AFTER_DEPLOY


def test_a_take_claimed_again_after_a_lane_wait_still_says_what_it_resumes_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Handed back, then deferred into the recording lane: its execution no longer says it was handed back
    (``resumed_after`` answers ``None``), its next claim reads the relaunch from its wait."""
    from app.services import orchestration_engine

    slots: list[Any] = []

    async def run(self: Any, job_id: str, cancel_event: Any, *, lane: Any = None) -> Any:
        slots.append(lane)
        return SimpleNamespace(kind="done", error=None, lane=None)

    async def commit() -> None:
        return None

    async def load_on(*_args: Any, **_kwargs: Any) -> recording_lane.Load:
        return recording_lane.Load()

    async def end_hold(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(adapters.VideoTakeAdapter, "_run", run)
    monkeypatch.setattr(adapters, "resumed_after", lambda _execution: None)
    monkeypatch.setattr(adapters, "_ended", lambda *_args: None)
    monkeypatch.setattr(adapters, "_result", lambda outcome: outcome)
    monkeypatch.setattr(adapters, "relaunched_take", lambda _execution: False)
    monkeypatch.setattr(recording_lane, "load_on", load_on)
    monkeypatch.setattr(orchestration_engine, "end_hold", end_hold)
    ctx: Any = SimpleNamespace(
        db=SimpleNamespace(commit=commit), worker_id="worker-2", stopping=None, cancel_event=None
    )
    execution: Any = SimpleNamespace(
        id=uuid.uuid4(),
        payload={"take_id": str(uuid.uuid4()), recording_lane.WAIT_KEY: _wait(resumed=AFTER_DEPLOY).as_dict()},
        adapter_state=recording_lane.WAITING_STATE,
    )
    asyncio.run(adapters.VideoTakeAdapter().execute(ctx, execution))
    (slot,) = slots
    assert slot.resumed == AFTER_DEPLOY
    assert slot.waited is not None and slot.waited.resumed == AFTER_DEPLOY


def test_a_relaunched_take_says_it_from_its_first_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its start URL missing, the run ends right after its first stage: the stage written says the relaunch."""
    script = validate_take_script(
        {"start_url": "https://app.example.com/", "steps": [{"action": "wait", "seconds": 1}]}
    )
    take = VideoTake(id=uuid.uuid4(), user_id=uuid.uuid4(), name="Tour", status=JOB_PENDING, script=script)
    stages: list[str | None] = []

    class _Db:
        async def get(self, _model: Any, _key: Any) -> VideoTake:
            return take

        async def commit(self) -> None:
            stages.append(take.stage)

    class _Session:
        async def __aenter__(self) -> _Db:
            return _Db()

        async def __aexit__(self, *_exc: object) -> None:
            return None

    async def earlier(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {}

    async def mark(*_args: Any, **_kwargs: Any) -> None:
        return None

    parsed = spec.parse_take_script(take.script)
    monkeypatch.setattr(runners, "async_session", _Session)
    monkeypatch.setattr(take_state, "load_earlier_finds", earlier)
    monkeypatch.setattr(jobs, "mark", mark)
    monkeypatch.setattr(take_repair, "repair_source", lambda _capture: None)
    monkeypatch.setattr(take_repair, "resume_point", lambda _capture: None)
    monkeypatch.setattr(spec, "parse_take_script", lambda _raw: parsed.model_copy(update={"start_url": None}))
    lane = recording_lane.Slot("worker-2", uuid.uuid4(), resumed=AFTER_DEPLOY)
    outcome = asyncio.run(runners.run_take(str(take.id), lane=lane))
    assert outcome.kind == "done"
    assert stages[0] == f"Starting the browser (relaunched {AFTER_DEPLOY})"
