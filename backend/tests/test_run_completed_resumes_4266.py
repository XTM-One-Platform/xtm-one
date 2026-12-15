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

"""``run.completed`` says the real resumes of a run (#4266).

* a completed run resumed once after a graceful stop says ``resumes: 1``, ``resumed: true`` and the
  calls its earlier attempt completed, never ``partial`` or ``lost_to_restarts`` for the resume alone;
* a run that never resumed says ``resumes: 0``, ``resumed: false``, ``completed_calls: 0``;
* failed and cancelled runs keep their meaning (#4228, #3568);
* the engine's publisher reads the resume history for every terminal reason;
* a listener filters ``run.completed`` on ``resumed``;
* a delegated child run, whose resumes live on its background task, says them too (#4860).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.services import assignment_run_resume as resume
from app.services import platform_events as pe
from app.services.background_checkpoint import (COMPLETED_CALLS_KEY,
                                                HANDED_BACK_KEY, RESUMES_KEY)


def _resumed_once(calls: int = 12) -> dict:
    return {"type": "work_item", RESUMES_KEY: [{"attempt": 1, "graceful": True, COMPLETED_CALLS_KEY: calls}]}


def _completed(context: dict) -> dict:
    return pe.run_data(
        run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="completed", prior_work=resume.prior_work(context)
    )


def test_a_completed_run_resumed_once_says_its_resume_and_its_replayed_calls():
    data = _completed(_resumed_once(12))
    assert data["resumes"] == 1
    assert data["resumed"] is True
    assert data["completed_calls"] == 12
    assert data["lost_to_restarts"] is False
    assert data["partial"] is False
    assert data["stop_reason"] is None


def test_a_clean_completed_run_says_no_resume():
    data = _completed({"type": "work_item"})
    assert data["resumes"] == 0
    assert data["resumed"] is False
    assert data["completed_calls"] == 0
    assert data["lost_to_restarts"] is False
    assert data["partial"] is False


def test_a_completed_run_with_a_stop_reason_stays_partial_whatever_its_resumes():
    data = pe.run_data(
        run_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        reason="completed",
        stop_reason="deadline",
        prior_work=resume.prior_work(_resumed_once(3)),
    )
    assert data["partial"] is True and data["resumes"] == 1 and data["resumed"] is True


def test_failed_and_cancelled_runs_keep_their_meaning():
    failed = pe.run_data(
        run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", prior_work=resume.prior_work(_resumed_once(5))
    )
    assert failed["resumes"] == 1 and failed["completed_calls"] == 5 and failed["partial"] is True
    assert failed["resumed"] is True and failed["lost_to_restarts"] is False
    cancelled = pe.run_data(
        run_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        reason="cancelled",
        cancelled_completed_calls=4,
        prior_work=resume.prior_work({}),
    )
    assert cancelled["completed_calls"] == 4 and cancelled["partial"] is True
    assert cancelled["resumes"] == 0 and cancelled["resumed"] is False and cancelled["cancelled"] is True
    # A cancelled run that resumed says its resume, never partial for it alone.
    resumed_cancel = pe.run_data(
        run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="cancelled", prior_work=resume.prior_work(_resumed_once(2))
    )
    assert resumed_cancel["resumes"] == 1 and resumed_cancel["partial"] is False


def test_a_pending_hand_back_counts_as_one_resume():
    data = _completed({"type": "work_item", HANDED_BACK_KEY: {"attempt": 1}})
    assert data["resumes"] == 1 and data["resumed"] is True and data["partial"] is False


def test_resumed_is_a_filter_key_of_run_completed():
    assert "resumed" in pe.PLATFORM_EVENTS["run.completed"]["filter_keys"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["completed", "failed", "cancelled"])
async def test_the_engine_publishes_the_resume_history_for_every_terminal_reason(monkeypatch, reason):
    from app.services import assignment_engine as ae

    published: list[tuple[str, dict]] = []

    async def publish(name, data):
        published.append((name, data))

    monkeypatch.setattr(pe, "publish", publish)
    run = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        parent_run_id=None,
        user_id=None,
        is_company_managed=True,
        stop_reason=None,
        cancelled_completed_calls=None,
        trigger_context=_resumed_once(12),
    )
    await ae.publish_run_event(run, f"run.{'failed' if reason != 'completed' else 'completed'}", reason=reason)
    ((_name, data),) = published
    assert data["resumes"] == 1 and data["resumed"] is True and data["completed_calls"] == 12


def _delegated_run(task_prior_work: tuple[int, int] | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        assignment_id=None,
        parent_run_id=None,
        user_id=None,
        is_company_managed=True,
        stop_reason=None,
        cancelled_completed_calls=None,
        trigger_context={},
        actions_count=40,
        task_prior_work=task_prior_work,
    )


class _FakeResult:
    def __init__(self, meta: dict | None) -> None:
        self._meta = meta

    def scalar_one_or_none(self) -> dict | None:
        return self._meta


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *_exc) -> None:
        return None


class _FakeSession:
    """The ending session of a delegated run: the run row, then its background task by id."""

    def __init__(self, meta: dict | None, run: object | None = None) -> None:
        self._meta = meta
        self._run = run
        self.statements: list = []
        self.sync_session = object()

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, statement) -> object:
        self.statements.append(statement)
        if self._run is not None:
            run, self._run = self._run, None
            return SimpleNamespace(scalar_one_or_none=lambda: run)
        return _FakeResult(self._meta)


def _run_of_task(task_id: uuid.UUID | None) -> SimpleNamespace:
    payload = {"trigger_type": "delegation"}
    if task_id is not None:
        payload["sub_agent_task_id"] = str(task_id)
    return SimpleNamespace(id=uuid.uuid4(), trigger_payload=payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["completed", "failed", "cancelled"])
async def test_a_delegated_run_says_the_resumes_its_task_recorded(monkeypatch, reason):
    from app.services import assignment_engine as ae

    published: list[tuple[str, dict]] = []

    async def publish(name, data):
        published.append((name, data))

    monkeypatch.setattr(pe, "publish", publish)
    await ae.publish_run_event(_delegated_run((1, 32)), "run.completed", reason=reason)
    ((_name, data),) = published
    assert data["resumes"] == 1 and data["resumed"] is True and data["completed_calls"] == 32


@pytest.mark.asyncio
async def test_an_unresumed_delegated_run_still_says_no_resume(monkeypatch):
    from app.services import assignment_engine as ae

    published: list[tuple[str, dict]] = []

    async def publish(name, data):
        published.append((name, data))

    monkeypatch.setattr(pe, "publish", publish)
    for task_work in ((0, 0), None):
        await ae.publish_run_event(_delegated_run(task_work), "run.completed", reason="completed")
    assert all(d["resumes"] == 0 and d["resumed"] is False and d["completed_calls"] == 0 for _, d in published)


@pytest.mark.asyncio
async def test_the_task_of_a_delegated_run_is_read_for_its_resumes():
    from app.services import sub_agent

    task_id = uuid.uuid4()
    meta = {"assignment_run_id": "x", **_resumed_once(32)}
    assert await sub_agent._delegated_task_prior_work(_FakeSession(meta), _run_of_task(task_id)) == (1, 32)
    handed_back = {"assignment_run_id": "x", HANDED_BACK_KEY: {"attempt": 1}}
    assert await sub_agent._delegated_task_prior_work(_FakeSession(handed_back), _run_of_task(task_id)) == (1, 0)
    assert await sub_agent._delegated_task_prior_work(_FakeSession(None), _run_of_task(task_id)) is None
    assert sub_agent.task_prior_work_of(None) is None


@pytest.mark.asyncio
async def test_the_task_is_read_by_primary_key_never_by_metadata():
    """The ending reads the task by its id: no scan of sub_agent_tasks on metadata_json (#4860 review)."""
    from app.services import sub_agent

    task_id = uuid.uuid4()
    session = _FakeSession({**_resumed_once(3)})
    await sub_agent._delegated_task_prior_work(session, _run_of_task(task_id))
    ((statement,),) = [session.statements]
    sql = str(statement.compile(compile_kwargs={"literal_binds": False}))
    assert "sub_agent_tasks.id =" in sql and "metadata_json" not in sql.split("WHERE", 1)[1]
    # No task id on the run (a consult or transfer run, a run created before the key): no read.
    bare = _FakeSession({**_resumed_once(3)})
    assert await sub_agent._delegated_task_prior_work(bare, _run_of_task(None)) is None
    assert bare.statements == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_a_delegated_run_ending_publishes_its_task_resumes(monkeypatch, status):
    """A delegated child run resumed in-turn after 32 calls ends: its run.* event says it (#4860)."""
    import asyncio

    import sqlalchemy.event
    from app.services import sub_agent

    hooks: list = []
    monkeypatch.setattr(sqlalchemy.event, "listen", lambda _target, _name, fn, **_kw: hooks.append(fn))
    monkeypatch.setattr("app.services.in_process_runs.untrack_in_process_run", lambda _rid: None)

    async def no_roi(_db, _run):
        return None

    monkeypatch.setattr(sub_agent, "_record_delegated_run_roi", no_roi)
    monkeypatch.setattr(sub_agent, "_sweep_delegated_run_tasks_after_commit", lambda *_a: None)
    published: list[tuple[str, dict]] = []

    async def publish(name, data):
        published.append((name, data))

    monkeypatch.setattr(pe, "publish", publish)
    run = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        assignment_id=None,
        parent_run_id=None,
        trigger_context={},
        user_id=None,
        is_company_managed=True,
        stop_reason=None,
        status="running",
        messages=[],
        trigger_payload={"trigger_type": "delegation", "sub_agent_task_id": str(uuid.uuid4())},
    )
    meta = {"assignment_run_id": str(run.id), **_resumed_once(32)}
    await sub_agent.update_assignment_run(_FakeSession(meta, run=run), str(run.id), status)
    (hook,) = hooks
    hook(None)
    await asyncio.gather(*list(sub_agent._DELEGATED_RUN_EVENT_TASKS))
    ((_name, data),) = published
    assert data["resumes"] == 1 and data["resumed"] is True and data["completed_calls"] >= 32
