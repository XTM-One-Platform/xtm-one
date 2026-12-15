"""A background task cancelled while its turn ran keeps what it did (#3568).

Cancelling a running task used to discard the late result: ``get_task_result``
answered ``cancelled`` with nothing, and the child run's ``run.failed`` said
``partial: false, completed_calls: 0`` however many calls the task had made.
Every cancel of a task whose turn had started (its spawning agent's, the parent
run's end, a run deleted or stopped, an administrator's) now keeps the answer so
far, the files, the ledger and the run's log, marked ``partial``, and the event
counts the completed calls. Nothing is delivered to a conversation. The user's
chat abort (``cancel_tasks_for_conversation``) is unchanged.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from app.llm.base import ChatMessage
from app.services import assignment_engine as engine
from app.services import background_checkpoint
from app.services import platform_events as pe
from app.services import sub_agent
from app.tools.base import ToolCall

ANSWER = "Converted rules 1 and 2; rule 3 still to do."


def _checkpoint_payload(calls: int = 2, text: str = "Converted rule 1 so far.") -> str:
    entries: list[dict[str, Any]] = [{"role": "user", "content": "convert the rules"}]
    for n in range(calls):
        entries.append(
            {"role": "assistant", "content": "", "tool_calls": [{"id": f"c{n}", "name": "convert", "arguments": {}}]}
        )
        entries.append({"role": "tool", "content": f"rule {n} done", "tool_call_id": f"c{n}"})
    entries.append({"role": "assistant", "content": text})
    return json.dumps({"turn_id": "attempt-1", background_checkpoint.COMPLETED_CALLS_KEY: calls, "entries": entries})


class _Redis:
    def __init__(self, store: dict[str, str]) -> None:
        self.store = store

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


@pytest.fixture
def checkpoints(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    store: dict[str, str] = {}

    async def _redis() -> _Redis:
        return _Redis(store)

    monkeypatch.setattr(background_checkpoint, "_redis", _redis)
    return store


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    listeners: list[Any] = []
    published: list[tuple[Any, str, dict[str, Any]]] = []

    def _listen(_target: Any, name: str, fn: Any, **_kw: Any) -> None:
        listeners.append(fn)

    async def _publish(run: Any, name: str, *, reason: str, error: str | None = None) -> None:
        published.append((run, name, {"reason": reason, "error": error}))

    import sqlalchemy.event

    monkeypatch.setattr(sqlalchemy.event, "listen", _listen)
    monkeypatch.setattr(engine, "publish_run_event", _publish)
    return {"listeners": listeners, "published": published}


async def _commit(events: dict[str, Any]) -> None:
    for fn in list(events["listeners"]):
        fn(object())
    events["listeners"].clear()
    await asyncio.sleep(0)
    await asyncio.sleep(0)


def _run(**extra: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "assignment_id": None,
        "parent_run_id": uuid.uuid4(),
        "trigger_context": {},
        "user_id": uuid.uuid4(),
        "is_company_managed": False,
        "stop_reason": None,
        "status": "running",
        "error": None,
        "completed_at": None,
        "messages": None,
    }
    base.update(extra)
    return SimpleNamespace(**base)


def _task(run: SimpleNamespace, *, parent_run_id: str | None = None, **extra: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "parent_agent_id": uuid.uuid4(),
        "target_agent_id": uuid.uuid4(),
        "task_description": "convert the rules",
        "conversation_id": uuid.uuid4(),
        "status": "running",
        "result": None,
        "error": None,
        "completed_at": None,
        "created_at": datetime.now(UTC),
        "started_at": datetime.now(UTC),
        "metadata_json": {
            "parent_run_id": parent_run_id or str(uuid.uuid4()),
            "assignment_run_id": str(run.id),
        },
    }
    base.update(extra)
    return SimpleNamespace(**base)


class _Scalar:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row


class _Session:
    def __init__(self, *rows: Any) -> None:
        self._rows = list(rows)
        self.sync_session = object()
        self.commits = 0

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, *_a: object, **_k: object) -> _Scalar:
        return _Scalar(self._rows.pop(0) if self._rows else None)

    async def commit(self) -> None:
        self.commits += 1


def _turn_messages() -> list[ChatMessage]:
    messages: list[ChatMessage] = [ChatMessage(role="user", content="convert the rules")]
    for n in range(2):
        messages.append(
            ChatMessage(role="assistant", content="", tool_calls=[ToolCall(id=f"c{n}", name="convert", arguments={})])
        )
        messages.append(ChatMessage(role="tool", content=f"rule {n} done", tool_call_id=f"c{n}"))
    return messages


async def _worker_ends_turn(task: Any, run: Any) -> _Session:
    """The worker's terminal write after the kill: the discard guard's keep."""
    session = _Session(run)
    with patch.object(sub_agent, "_record_result_files", new=AsyncMock(return_value=[])):
        await sub_agent._record_ledger_on_killed_task(
            cast(Any, session),
            cast(Any, task),
            evaluation_chain=False,
            loop_outcome={},
            retries=0,
            partial=False,
            chat_messages=_turn_messages(),
            answer=ANSWER,
            file_context=None,
            inherited_file_ids=set(),
            completed_calls=2,
        )
    return session


def _assert_kept(task: Any, run: Any) -> None:
    assert task.status == "cancelled"
    assert task.result == ANSWER
    assert task.metadata_json["partial"] is True
    assert task.metadata_json["delivery_suppressed"] is True
    assert task.metadata_json[sub_agent.PARTIAL_RESULT_KEY]["completed_calls"] >= 2
    assert run.status == "cancelled"
    assert run.messages and any(m.get("role") == "tool" for m in run.messages)
    # Never delivered: a cancelled row is suppressed, whatever its result.
    assert sub_agent._delivery_suppressed(cast(Any, task)) is True


@pytest.mark.asyncio
async def test_the_agent_cancel_keeps_the_partial_work_and_counts_the_calls(
    checkpoints: dict[str, str], events: dict[str, Any]
) -> None:
    run = _run()
    task = _task(run)
    checkpoints[background_checkpoint.checkpoint_key(task.id)] = _checkpoint_payload()
    from app.services import orchestration_engine

    session = _Session(task, run)
    with (
        patch("app.core.database.async_session", lambda: session),
        patch.object(orchestration_engine, "get_execution_by_dedup_key", new=AsyncMock(return_value=None)),
        patch.object(sub_agent, "_update_task_delegation", new=AsyncMock()),
        patch.object(sub_agent, "publish_task_event", new=AsyncMock()),
        patch.object(sub_agent, "_deliver_task_result", new=AsyncMock()) as deliver,
    ):
        await sub_agent.cancel_sub_agent_task(
            str(task.id), str(task.user_id), spawned_by=str(task.parent_agent_id), cancelled_by_run_id=str(uuid.uuid4())
        )
        # At the cancel: the checkpoint's work is on the row already.
        assert task.result == "Converted rule 1 so far."
        assert task.metadata_json["partial"] is True
        await _commit(events)
        [(snapshot, name, data)] = events["published"]
        assert name == "run.failed" and data["reason"] == "cancelled"
        assert snapshot.cancelled_completed_calls == 2
        payload = pe.run_data(
            run_id=snapshot.id,
            agent_id=snapshot.agent_id,
            reason="cancelled",
            cancelled_completed_calls=snapshot.cancelled_completed_calls,
        )
        assert payload["cancelled"] is True and payload["partial"] is True and payload["completed_calls"] >= 2

        # The turn then ends: its whole answer and log are kept, nothing delivered.
        await _worker_ends_turn(task, run)
        deliver.assert_not_called()
    _assert_kept(task, run)


@pytest.mark.asyncio
async def test_get_task_result_returns_the_partial_output(checkpoints: dict[str, str]) -> None:
    run = _run()
    task = _task(run, status="cancelled", result=ANSWER)
    task.metadata_json.update({"partial": True, sub_agent.PARTIAL_RESULT_KEY: {"completed_calls": 2, "has_text": True}})
    session = _Session(task)
    with patch("app.core.database.async_session", lambda: session):
        result = await sub_agent.get_task_result(cast(Any, None), str(task.id), str(task.user_id))
    assert result is not None
    assert result["status"] == "cancelled" and result["partial"] is True
    assert result["result"] == ANSWER and result["completed_calls"] == 2


@pytest.mark.asyncio
async def test_the_parent_run_end_keeps_the_partial_work_of_a_running_child_and_grandchild(
    checkpoints: dict[str, str], events: dict[str, Any]
) -> None:
    """The parent run ends while child A runs, A having delegated B: both keep what they did."""
    parent = str(uuid.uuid4())
    run_a = _run()
    task_a = _task(run_a, parent_run_id=parent)
    run_b = _run(parent_run_id=run_a.id)
    task_b = _task(run_b, parent_run_id=str(run_a.id))
    for task in (task_a, task_b):
        checkpoints[background_checkpoint.checkpoint_key(task.id)] = _checkpoint_payload()
    runs = {str(run_a.id): run_a, str(run_b.id): run_b}
    reads: list[Any] = []

    class _Db:
        sync_session = object()

        async def execute(self, stmt: Any, *_a: object, **_k: object) -> Any:
            reads.append(stmt)
            if len(reads) == 1:
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [task_a, task_b]))
            # The child run reads, in task order.
            return _Scalar(runs[[str(run_a.id), str(run_b.id)][len(reads) - 2]])

    with patch.object(sub_agent, "_update_task_delegation", new=AsyncMock()):
        count = await sub_agent.mark_sub_agent_tasks_cancelled_for_runs(
            cast(Any, _Db()), [parent], reason=sub_agent.RUN_CANCELLED_TASK_REASON
        )
    assert count == 2
    await _commit(events)
    assert len(events["published"]) == 2
    assert all(snapshot.cancelled_completed_calls == 2 for snapshot, _n, _d in events["published"])
    for task, run in ((task_a, run_a), (task_b, run_b)):
        await _worker_ends_turn(task, run)
        _assert_kept(task, run)


@pytest.mark.asyncio
async def test_a_gone_parent_sweep_keeps_a_started_task_partial_work(
    checkpoints: dict[str, str], events: dict[str, Any]
) -> None:
    run = _run()
    task = _task(run, status="pending")
    checkpoints[background_checkpoint.checkpoint_key(task.id)] = _checkpoint_payload()
    session = _Session(run)
    with patch.object(sub_agent, "_update_task_delegation", new=AsyncMock()):
        await sub_agent.cancel_task_of_gone_parent(cast(Any, session), cast(Any, task), parent_status="completed")
    assert task.status == "cancelled"
    assert task.result == "Converted rule 1 so far."
    assert task.metadata_json["partial"] is True
    assert task.metadata_json[sub_agent.PARTIAL_RESULT_KEY]["completed_calls"] == 2
    assert run.messages and any(m.get("role") == "tool" for m in run.messages)


@pytest.mark.asyncio
async def test_a_task_that_never_started_keeps_nothing_and_says_no_call(
    checkpoints: dict[str, str], events: dict[str, Any]
) -> None:
    run = _run(status="pending")
    task = _task(run, status="pending", started_at=None)
    session = _Session(run)
    with patch.object(sub_agent, "_update_task_delegation", new=AsyncMock()):
        await sub_agent.cancel_task_of_gone_parent(cast(Any, session), cast(Any, task), parent_status="failed")
    assert sub_agent.KEEP_PARTIAL_WORK_KEY not in task.metadata_json
    assert "partial" not in task.metadata_json
    await _commit(events)
    [(snapshot, _name, _data)] = events["published"]
    assert snapshot.cancelled_completed_calls is None


@pytest.mark.asyncio
async def test_the_user_chat_abort_still_leaves_a_running_task_to_finish(checkpoints: dict[str, str]) -> None:
    """``cancel_tasks_for_conversation`` is unchanged: a running task is only muted."""
    run = _run()
    task = _task(run)
    from app.services import orchestration_engine

    class _Conv:
        sync_session = object()

        async def __aenter__(self) -> _Conv:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def execute(self, *_a: object, **_k: object) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [task]))

        async def commit(self) -> None:
            return None

    with (
        patch("app.core.database.async_session", lambda: _Conv()),
        patch.object(orchestration_engine, "get_execution_by_dedup_key", new=AsyncMock(return_value=None)),
        patch.object(sub_agent, "_cancel_partner_tasks", new=AsyncMock()),
    ):
        cancelled = await sub_agent.cancel_tasks_for_conversation(None, str(task.conversation_id))
    assert cancelled == 0
    assert task.status == "running"
    assert task.metadata_json["delivery_suppressed"] is True
    assert sub_agent.KEEP_PARTIAL_WORK_KEY not in task.metadata_json


def test_a_cancelled_run_with_no_call_stays_not_partial() -> None:
    payload = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="cancelled", cancelled_completed_calls=0)
    assert payload["partial"] is False and payload["completed_calls"] == 0
    # A failure never reads a cancel's count.
    failed = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", cancelled_completed_calls=3)
    assert failed["partial"] is False and failed["completed_calls"] == 0
