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

"""``run.*`` events carry the run's own tool-call count (#4547).

* a completed run with 24 recorded actions and no resume says ``actions: 24``, ``acted: true``,
  ``completed_calls: 0``, ``resumes: 0``;
* a run resumed once with 12 replayed calls and 8 more says ``resumes: 1``, ``completed_calls: 12``,
  ``actions: 20`` (the resumed attempt's record holds the replayed calls: never summed twice);
* a run that made no call says ``actions: 0``, ``acted: false``;
* the engine's publisher reads ``actions_taken``, a delegated child run's snapshot its log;
* ``actions`` and ``acted`` are filter keys of ``run.completed`` and ``run.failed``;
* a first attempt dead-lettered by its deadline after 3 completed calls keeps 3 ``actions_taken`` and a
  log, and its ``run.failed`` says ``actions: 3``, ``acted: true``, ``partial: true``,
  ``stop_reason: deadline`` (#5133); with an empty checkpoint it still says ``actions: 0``.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.llm.base import ChatMessage
from app.services import assignment_run_resume as resume
from app.services import background_checkpoint
from app.services import platform_events as pe
from app.services.background_checkpoint import COMPLETED_CALLS_KEY, RESUMES_KEY
from app.tools.base import ToolCall


def _resumed_once(calls: int) -> dict[str, Any]:
    return {"type": "work_item", RESUMES_KEY: [{"attempt": 1, "graceful": True, COMPLETED_CALLS_KEY: calls}]}


def _completed(context: dict[str, Any], *, actions: int | None) -> dict[str, Any]:
    return pe.run_data(
        run_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        reason="completed",
        prior_work=resume.prior_work(context),
        actions=actions,
    )


def test_a_clean_run_says_its_own_calls_beside_a_zero_completed_calls() -> None:
    data = _completed({"type": "work_item"}, actions=24)
    assert data["actions"] == 24 and data["acted"] is True
    assert data["completed_calls"] == 0 and data["resumes"] == 0 and data["resumed"] is False
    assert data["partial"] is False


def test_a_resumed_run_counts_its_replayed_calls_once() -> None:
    # The resumed attempt replays 12 calls then makes 8: its record holds 20.
    data = _completed(_resumed_once(12), actions=20)
    assert data["resumes"] == 1 and data["completed_calls"] == 12 and data["actions"] == 20
    assert data["acted"] is True and data["partial"] is False


def test_actions_never_reads_below_the_replayed_calls() -> None:
    data = _completed(_resumed_once(12), actions=None)
    assert data["actions"] == 12 and data["acted"] is True


def test_an_idle_run_says_no_action() -> None:
    data = _completed({"type": "work_item"}, actions=0)
    assert data["actions"] == 0 and data["acted"] is False
    assert pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4())["actions"] == 0


def test_a_cancelled_run_counts_its_completed_calls_as_actions() -> None:
    data = pe.run_data(
        run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="cancelled", cancelled_completed_calls=4, actions=None
    )
    assert data["completed_calls"] == 4 and data["actions"] == 4 and data["partial"] is True


@pytest.mark.parametrize("event", ["run.completed", "run.failed"])
def test_actions_and_acted_are_filter_keys(event: str) -> None:
    keys = pe.PLATFORM_EVENTS[event]["filter_keys"]
    assert {"actions", "acted"} <= set(keys)
    assert len(keys) == len(set(keys))


def test_actions_in_log_counts_answered_calls_only() -> None:
    log = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}, {"id": "b"}, {"id": "c"}]},
        {"role": "tool", "tool_call_id": "a", "content": "ok"},
        {"role": "tool", "tool_call_id": "b", "content": "ok"},
        {"role": "tool", "tool_call_id": "c", "content": "cut", "not_run": "budget"},
        {"role": "assistant", "content": "done"},
    ]
    assert pe.actions_in_log(log) == 2
    assert pe.actions_in_log(None) == 0
    assert pe.actions_in_log(["not a message"]) == 0


def _run(**extra: Any) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        parent_run_id=None,
        user_id=None,
        is_company_managed=True,
        stop_reason=None,
        cancelled_completed_calls=None,
        trigger_context={"type": "work_item"},
        **extra,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"actions_taken": [{"tool": f"t{i}"} for i in range(24)]}, 24),
        ({"actions_taken": []}, 0),
        ({"actions_count": 3}, 3),
        ({"messages": [{"role": "tool", "content": "x"}, {"role": "tool", "content": "y"}]}, 2),
        ({}, 0),
    ],
)
async def test_the_engine_publishes_the_runs_actions(
    monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any], expected: int
) -> None:
    from app.services import assignment_engine as ae

    published: list[tuple[str, dict[str, Any]]] = []

    async def publish(name: str, data: dict[str, Any]) -> None:
        published.append((name, data))

    monkeypatch.setattr(pe, "publish", publish)
    await ae.publish_run_event(_run(**extra), "run.completed", reason="completed")
    ((_name, data),) = published
    assert data["actions"] == expected and data["acted"] is (expected > 0)
    assert data["completed_calls"] == 0 and data["resumes"] == 0


class _Redis:
    """A Redis store whose compare-and-set keeps a later or ended place, as the checkpoint's script does."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: Any = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def eval(
        self, script: Any, numkeys: int, key: str, payload: str, epoch: int, attempt: int, ttl: Any
    ) -> int:
        doc = json.loads(self.store[key]) if key in self.store else {}
        stored = doc.get("place") if isinstance(doc, dict) else None
        if isinstance(stored, list):
            place, own = (int(stored[0]), int(stored[1])), (int(epoch), int(attempt))
            if place > own or (doc.get("ended") is True and place == own):
                return 0
        self.store[key] = payload
        return 1

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(background_checkpoint, "_redis", _client)
    return fake


def _call_round(call_id: str) -> list[ChatMessage]:
    return [
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id=call_id, name="web_fetch", arguments={"url": f"https://example.org/{call_id}"})],
        ),
        ChatMessage(role="tool", content=f"result {call_id}", tool_call_id=call_id, name="web_fetch"),
    ]


def _dead_lettered(run_id: uuid.UUID) -> tuple[SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    run = _run(
        status="running",
        error=None,
        completed_at=None,
        failure_cause=None,
        failure_determination=None,
        messages=None,
        actions_taken=None,
    )
    run.id = run_id
    run.trigger_context = {}
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: run)), commit=AsyncMock()
    )
    execution = SimpleNamespace(
        payload={"run_id": str(run_id)},
        last_error="Deadline exceeded",
        attempt_count=1,
        max_attempts=3,
        state="dead_letter",
        deadline_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    return run, session, execution


async def _dead_letter_then_event(
    monkeypatch: pytest.MonkeyPatch, run: Any, session: Any, execution: Any
) -> dict[str, Any]:
    from app.services import assignment_engine as ae
    from app.services.orchestration_adapters.assignment import AssignmentAdapter

    monkeypatch.setattr("app.services.assignment_run_wake.schedule", lambda run_id: None)
    monkeypatch.setattr("app.services.integration_tools.cancel_run_partner_tasks", AsyncMock())
    failed_published = AsyncMock()
    monkeypatch.setattr(ae, "_publish_run_failed", failed_published)
    published: list[dict[str, Any]] = []

    async def publish(name: str, data: dict[str, Any]) -> None:
        published.append(data)

    monkeypatch.setattr(pe, "publish", publish)
    context: Any = SimpleNamespace(db=session)
    await AssignmentAdapter().on_dead_letter(context, execution)
    failed_published.assert_awaited_once()
    await ae.publish_run_event(run, "run.failed", reason="failed", error=run.error)
    (data,) = published
    return data


@pytest.mark.asyncio
async def test_a_first_attempt_dead_lettered_by_its_deadline_keeps_its_calls(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    run_id = uuid.uuid4()
    checkpoint = resume.checkpoint_for(str(run_id), replay=None, attempt=1, place=(0, 1))
    checkpoint.offer([*_call_round("a"), *_call_round("b"), *_call_round("c")])
    assert checkpoint._task is not None
    await checkpoint._task
    run, session, execution = _dead_lettered(run_id)

    data = await _dead_letter_then_event(monkeypatch, run, session, execution)

    assert run.status == "failed" and run.stop_reason == "deadline"
    assert [a["tool"] for a in run.actions_taken] == ["web_fetch"] * 3
    assert pe.actions_in_log(run.messages) == 3
    assert run.messages[-1] == {"role": "assistant", "content": resume.DEAD_LETTER_DEADLINE_NOTE}
    assert data["actions"] == 3 and data["acted"] is True and data["partial"] is True
    assert data["completed_calls"] == 3 and data["stop_reason"] == "deadline"
    # The checkpoint still gives way to the tombstone: nothing is left to resume.
    stored = json.loads(redis.store[background_checkpoint.checkpoint_key(resume.checkpoint_id(run_id))])
    assert stored["ended"] is True and "entries" not in stored
    # A retry run starts without the dead letter's record.
    assert resume.DEAD_LETTER_WORK_KEY not in (resume.without_resume_state(run.trigger_context) or {})


@pytest.mark.asyncio
async def test_a_run_dead_lettered_with_an_empty_checkpoint_still_says_no_action(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    run, session, execution = _dead_lettered(uuid.uuid4())

    data = await _dead_letter_then_event(monkeypatch, run, session, execution)

    assert run.status == "failed" and run.error == "Deadline exceeded"
    assert run.messages is None and run.actions_taken is None and run.stop_reason is None
    assert data["actions"] == 0 and data["acted"] is False and data["partial"] is False
    assert data["stop_reason"] is None


@pytest.mark.asyncio
async def test_an_unreadable_checkpoint_never_blocks_the_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("redis down")

    monkeypatch.setattr(resume, "load_replay", broken)
    run = SimpleNamespace(id=uuid.uuid4(), messages=None, actions_taken=None, trigger_context={}, stop_reason=None)

    assert await resume.keep_dead_letter_work(run, deadline=True) == 0
    assert run.messages is None and run.trigger_context == {} and run.stop_reason is None


def test_dead_letter_work_reaches_only_a_failed_event() -> None:
    work = {"completed_calls": 2, "stop_reason": "deadline"}
    failed = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", dead_letter_work=work)
    assert failed["partial"] is True and failed["actions"] == 2 and failed["stop_reason"] == "deadline"
    completed = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="completed", dead_letter_work=work)
    assert completed["partial"] is False and completed["actions"] == 0


def test_a_delegated_child_runs_snapshot_counts_its_log() -> None:
    from app.services import sub_agent

    run = SimpleNamespace(messages=[{"role": "tool", "content": "x"}] * 5)
    assert sub_agent._logged_actions(run) == 5
    assert sub_agent._logged_actions(SimpleNamespace(messages=None)) == 0
