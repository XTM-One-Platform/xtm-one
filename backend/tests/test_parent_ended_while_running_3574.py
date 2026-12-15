"""A started background task cancelled for its ended parent says so and keeps its work (#3574).

The claim-time check (#3378) cancels a task whose parent run has ended. A task a worker already
ran must not be told it "ended before it ran", nor lose what its earlier attempts recorded: its
reason says it was running, no empty no-turn ledger replaces its ledger, and its run's
``run.failed`` says ``partial`` true with the real ``completed_calls``. A task that never started
keeps :data:`PARENT_ENDED_TASK_REASON`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from app.services import (assignment_run_resume, background_checkpoint,
                          platform_events, sub_agent)


class _Db:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


def _task(*, started: bool, status: str = "running", **meta) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        error=None,
        completed_at=None,
        started_at=datetime.now(UTC) if started else None,
        conversation_id=None,
        result=None,
        metadata_json={"parent_run_id": str(uuid.uuid4()), "assignment_run_id": str(uuid.uuid4()), **meta},
    )


@pytest.fixture
def wired(monkeypatch):
    seen: dict = {"runs": [], "delegations": [], "no_turn": []}

    async def _child_run(_db, task, *, now, error, cancelled_after_work=None):
        seen["runs"].append((task.id, error, cancelled_after_work))
        return True

    async def _delegation(_db, task_id, status, *, error):
        seen["delegations"].append((task_id, status, error))

    async def _stored(_task_id):
        return seen.get("stored_calls", 0)

    monkeypatch.setattr(sub_agent, "_cancel_child_run", _child_run)
    monkeypatch.setattr(sub_agent, "_update_task_delegation", _delegation)
    monkeypatch.setattr(sub_agent, "_record_no_turn_ledger", lambda task: seen["no_turn"].append(task.id))
    monkeypatch.setattr(background_checkpoint, "stored_completed_calls", _stored)
    return seen


@pytest.mark.asyncio
async def test_a_started_task_of_a_completed_parent_is_cancelled_as_running_and_keeps_its_work(wired):
    earlier_ledger = {"calls": 5, "input_tokens": 1200}
    task = _task(
        started=True,
        ledger=earlier_ledger,
        resumes=[{"cause": "lost", "completed_calls": 5}],
    )
    wired["stored_calls"] = 7
    db = _Db()

    reason = await sub_agent.cancel_task_of_gone_parent(db, task, parent_status="completed")

    assert task.status == "cancelled"
    assert reason.startswith(sub_agent.PARENT_ENDED_WHILE_RUNNING_REASON)
    assert sub_agent.PARENT_ENDED_TASK_REASON not in reason
    assert "completed" in reason and "7 tool call(s)" in reason
    # Its earlier ledger is kept, flagged partial; no empty no-turn ledger over it.
    assert wired["no_turn"] == []
    assert task.metadata_json["ledger"]["calls"] == 5
    assert task.metadata_json["ledger"]["partial"] is True
    assert task.metadata_json["partial"] is True
    assert task.metadata_json["completed_calls"] == 7
    assert task.metadata_json["delivery_suppressed"] is True
    # Its run is ended with the work it did, so run.failed says partial with the real count.
    assert wired["runs"] == [(task.id, reason, {"completed_calls": 7})]
    assert wired["delegations"] == [(str(task.id), "cancelled", reason)]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_a_late_worker_of_a_superseded_attempt_keeps_the_partial_ledger(wired):
    task = _task(started=True, ledger={"calls": 5}, resumes=[{"cause": "lost", "completed_calls": 5}])
    await sub_agent.cancel_task_of_gone_parent(_Db(), task, parent_status="completed")
    late_db = _Db()

    await sub_agent._record_ledger_on_killed_task(
        late_db,
        task,
        evaluation_chain=True,
        loop_outcome={"ledger": {"calls": 2}},
        retries=0,
        partial=False,
    )

    assert task.metadata_json["ledger"]["partial"] is True
    assert task.metadata_json["partial"] is True
    assert late_db.commits == 1


class _SweepDb(_Db):
    def __init__(self, rows) -> None:
        super().__init__()
        self.rows = rows

    async def execute(self, _statement):
        rows = self.rows
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))


@pytest.mark.asyncio
async def test_the_parent_end_sweep_tells_a_started_pending_task_apart(wired, monkeypatch):
    from app.services import orchestration_engine

    async def _no_execution(_db, _key):
        return None

    monkeypatch.setattr(orchestration_engine, "get_execution_by_dedup_key", _no_execution)
    started = _task(
        started=True, status="pending", ledger={"calls": 3}, resumes=[{"cause": "lost", "completed_calls": 3}]
    )
    never = _task(started=False, status="pending")
    db = _SweepDb([started, never])

    ids = await sub_agent.cancel_unstarted_tasks_of_ended_run(db, "r1")

    assert ids == [str(started.id), str(never.id)]
    assert started.error.startswith(sub_agent.PARENT_ENDED_WHILE_RUNNING_REASON)
    assert "3 tool call(s)" in started.error
    assert started.metadata_json["ledger"]["partial"] is True
    assert started.metadata_json["completed_calls"] == 3
    assert never.error == sub_agent.PARENT_ENDED_TASK_REASON
    assert wired["no_turn"] == [never.id]
    assert wired["runs"] == [
        (started.id, started.error, {"completed_calls": 3}),
        (never.id, never.error, None),
    ]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_the_count_is_the_highest_of_the_resumes_and_the_checkpoint(wired):
    task = _task(started=True, resumes=[{"cause": "lost", "completed_calls": 9}])
    wired["stored_calls"] = 4

    await sub_agent.cancel_task_of_gone_parent(_Db(), task, parent_status="failed")

    assert task.metadata_json["completed_calls"] == 9
    assert wired["runs"][0][2] == {"completed_calls": 9}


@pytest.mark.asyncio
async def test_get_task_result_reads_the_count_when_the_checkpoint_is_gone(wired):
    task = _task(
        started=True,
        resumes=[{"cause": "lost", "completed_calls": 6}],
        partial_result={"completed_calls": 2, "has_text": True},
    )
    wired["stored_calls"] = 0

    await sub_agent.cancel_task_of_gone_parent(_Db(), task, parent_status="completed")

    kept = task.metadata_json[sub_agent.PARTIAL_RESULT_KEY]
    assert kept == {"completed_calls": 6, "has_text": True}
    assert int(kept["completed_calls"]) == task.metadata_json["completed_calls"] == 6


@pytest.mark.asyncio
async def test_a_task_handed_back_and_pending_again_counts_as_started(wired):
    task = _task(started=False, status="pending", handed_back={"attempt": 1, "signal": "SIGTERM"})

    reason = await sub_agent.cancel_task_of_gone_parent(_Db(), task, parent_status="completed")

    assert reason.startswith(sub_agent.PARENT_ENDED_WHILE_RUNNING_REASON)
    assert wired["no_turn"] == []


@pytest.mark.asyncio
async def test_a_task_that_never_started_keeps_the_old_reason(wired):
    task = _task(started=False, status="pending")

    reason = await sub_agent.cancel_task_of_gone_parent(_Db(), task, parent_status="completed")

    assert reason.startswith(sub_agent.PARENT_ENDED_TASK_REASON)
    assert sub_agent.PARENT_ENDED_TASK_REASON == "Cancelled: the run that spawned it ended before it ran."
    assert wired["no_turn"] == [task.id]
    assert "partial" not in task.metadata_json
    assert wired["runs"] == [(task.id, reason, None)]  # the kwarg is not passed for a task that never ran


def test_a_child_run_cancelled_after_work_raises_a_partial_run_failed():
    record = {"completed_calls": 7}
    context = {assignment_run_resume.CANCELLED_AFTER_WORK_KEY: record}
    assert assignment_run_resume.cancelled_after_work_of(context) == record

    data = platform_events.run_data(
        run_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        reason="cancelled",
        error="Cancelled: ...",
        cancelled_after_work=assignment_run_resume.cancelled_after_work_of(context),
    )
    assert data["cancelled"] is True
    assert data["partial"] is True
    assert data["completed_calls"] == 7
    assert data["lost_to_restarts"] is False

    plain = platform_events.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="cancelled")
    assert plain["partial"] is False and plain["completed_calls"] == 0


@pytest.mark.asyncio
async def test_the_cancelled_child_run_records_the_work_it_did(monkeypatch):
    run = SimpleNamespace(
        id=uuid.uuid4(),
        status="running",
        error=None,
        completed_at=None,
        assignment_id=None,
        trigger_context={"parent_run_id": "p"},
    )

    class _Result:
        def scalar_one_or_none(self):
            return run

    class _RunDb:
        async def execute(self, _statement):
            return _Result()

    published: list = []
    monkeypatch.setattr(
        sub_agent,
        "_publish_delegated_run_ended_after_commit",
        lambda _db, child, status, error, **_kw: published.append((child.id, status)),
    )

    async def _no_checkpoint(_task):
        return None

    monkeypatch.setattr(sub_agent, "_keep_partial_work", _no_checkpoint)
    task = SimpleNamespace(metadata_json={"assignment_run_id": str(run.id)})

    ended = await sub_agent._cancel_child_run(
        _RunDb(), task, now=datetime.now(UTC), error="x", cancelled_after_work={"completed_calls": 3}
    )

    assert ended is True and run.status == "cancelled"
    assert run.trigger_context[assignment_run_resume.CANCELLED_AFTER_WORK_KEY] == {"completed_calls": 3}
    assert run.trigger_context["parent_run_id"] == "p"
    assert published == [(run.id, "cancelled")]


def test_recorded_completed_calls_reads_the_highest_resume():
    meta = {"resumes": [{"completed_calls": 2}, {"replayed_calls": 6}, {"completed_calls": 4}]}
    assert background_checkpoint.recorded_completed_calls(meta) == 6
    assert background_checkpoint.recorded_completed_calls(None) == 0
