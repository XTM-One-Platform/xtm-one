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
* ``actions`` and ``acted`` are filter keys of ``run.completed`` and ``run.failed``.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import assignment_run_resume as resume
from app.services import platform_events as pe
from app.services.background_checkpoint import COMPLETED_CALLS_KEY, RESUMES_KEY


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


def test_a_delegated_child_runs_snapshot_counts_its_log() -> None:
    from app.services import sub_agent

    run = SimpleNamespace(messages=[{"role": "tool", "content": "x"}] * 5)
    assert sub_agent._logged_actions(run) == 5
    assert sub_agent._logged_actions(SimpleNamespace(messages=None)) == 0
