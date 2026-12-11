"""The background task tools take an 8+ hex task id prefix (#4949).

An agent that wrote ``b17e0e4a`` in a note could not read that task's status
in a later run: every id was checked as a full UUID. A unique prefix among the
caller's own tasks (this user, spawned by this agent) now stands for the full
id; an unknown or ambiguous one is refused naming it, never a format error.
The run context also asks for full ids in notes, cards and briefs.
"""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.services import sub_agent as sub_agent_mod
from app.services.builtin_tools import handover
from app.services.builtin_tools import id_prefix as id_prefix_mod
from app.services.run_context import FULL_ID_RULE, format_run_context

TASK = "b17e0e4a-1111-4222-8333-444455556666"
TWIN = "b17e0e4a-9999-4aaa-8bbb-cccccccccccc"
OTHER = "0c0ffee0-1111-4222-8333-444455556666"


class _Tasks:
    """Tasks of (user, parent agent); ``ids_by_prefix`` reads them by its clauses."""

    def __init__(self, rows: list[tuple[str, str, str]]) -> None:
        self.rows = rows  # (task id, user id, parent agent id)
        self.clauses: list[Any] = []

    async def ids_by_prefix(self, _db: Any, _model: Any, prefix: str, clauses: Any = (), **_kw: Any) -> list:
        self.clauses = list(clauses)
        wanted = {str(c.right.value) for c in clauses}
        found = [
            (uuid.UUID(tid), "completed")
            for tid, user, parent in self.rows
            if tid.startswith(prefix) and {user, parent} >= wanted
        ]
        return sorted(found)


@pytest.fixture
def tasks(monkeypatch: pytest.MonkeyPatch):
    def _install(rows: list[tuple[str, str, str]]) -> _Tasks:
        fake = _Tasks(rows)
        monkeypatch.setattr(id_prefix_mod, "ids_by_prefix", fake.ids_by_prefix)

        @contextlib.asynccontextmanager
        async def _session():
            yield MagicMock()

        monkeypatch.setattr("app.core.database.async_session", _session)
        return fake

    return _install


def _executor(user_id: str, agent_id: str):
    built = handover.build_sub_agent_tools(
        MagicMock(),
        user_id=user_id,
        parent_agent_id=agent_id,
        handover_agents=[SimpleNamespace(id=uuid.uuid4(), name="Helper")],
    )
    assert built is not None
    return built[1]


def _statuses(monkeypatch: pytest.MonkeyPatch, known: set[str]) -> list[list[str]]:
    waited: list[list[str]] = []

    async def _wait(task_ids: Any, _user: Any, *_a: Any, **_k: Any) -> dict:
        ids = list(task_ids)
        waited.append(ids)
        return {t: ({"status": "completed"} if t in known else None) for t in ids}

    monkeypatch.setattr(sub_agent_mod, "wait_for_tasks", _wait)
    return waited


@pytest.mark.asyncio
async def test_a_prefix_reads_the_callers_own_task(monkeypatch, tasks) -> None:
    user, agent_a, agent_b = (str(uuid.uuid4()) for _ in range(3))
    fake = tasks([(TASK, user, agent_a)])
    waited = _statuses(monkeypatch, {TASK})

    answer = await _executor(user, agent_a)._handlers["check_task_status"]("b17e0e4a")

    assert waited == [[TASK]]
    assert answer == f"{TASK[:12]}: completed"
    # Looked up among this user's tasks spawned by this agent, never wider.
    assert {str(c.right.value) for c in fake.clauses} == {user, agent_a}

    # Agent B of the same user does not see A's task.
    other = await _executor(user, agent_b)._handlers["check_task_status"]("b17e0e4a")
    assert "no background task you can see has an id starting with `b17e0e4a`" in other
    assert "Invalid task_id format" not in other


@pytest.mark.asyncio
async def test_two_tasks_sharing_the_prefix_are_both_named(monkeypatch, tasks) -> None:
    user, agent = str(uuid.uuid4()), str(uuid.uuid4())
    tasks([(TASK, user, agent), (TWIN, user, agent)])
    waited = _statuses(monkeypatch, set())

    answer = await _executor(user, agent)._handlers["check_task_status"]("b17e0e4a")

    assert waited == []
    assert TASK in answer and TWIN in answer
    assert "call again with the full id" in answer


@pytest.mark.asyncio
async def test_a_full_id_and_a_prefix_in_one_call(monkeypatch, tasks) -> None:
    user, agent = str(uuid.uuid4()), str(uuid.uuid4())
    tasks([(TASK, user, agent), (OTHER, user, agent)])
    waited = _statuses(monkeypatch, {TASK, OTHER})

    answer = await _executor(user, agent)._handlers["check_task_status"](f"{OTHER},b17e0e4a")

    assert waited == [[OTHER, TASK]]
    assert answer.splitlines() == [f"{OTHER[:12]}: completed", f"{TASK[:12]}: completed"]


@pytest.mark.asyncio
async def test_results_and_cancel_resolve_the_prefix(monkeypatch, tasks) -> None:
    user, agent = str(uuid.uuid4()), str(uuid.uuid4())
    tasks([(TASK, user, agent)])
    read: list[str] = []
    cancelled: list[str] = []

    async def _result(_db: Any, task_id: str, _user: str) -> dict:
        read.append(task_id)
        return {"task_id": task_id, "status": "completed", "result": "done"}

    async def _cancel(task_id: str, _user: str, **_kw: Any) -> dict:
        cancelled.append(task_id)
        return {"task_id": task_id, "status": "cancelled", "was_running": True}

    monkeypatch.setattr(sub_agent_mod, "get_task_result", _result)
    monkeypatch.setattr(sub_agent_mod, "cancel_sub_agent_task", _cancel)
    handlers = _executor(user, agent)._handlers

    summary = await handlers["get_task_result"]("b17e0e4a")
    full = await handlers["get_full_task_result"]("b17e0e4a")
    stopped = await handlers["cancel_background_task"]("b17e0e4a")

    assert read == [TASK, TASK]
    assert summary.startswith(f"{TASK[:12]}: completed")
    assert full == "done"
    assert cancelled == [TASK]
    assert stopped == f"{TASK}: cancelled (was running)"


@pytest.mark.asyncio
async def test_a_value_that_is_no_prefix_keeps_the_format_message(monkeypatch, tasks) -> None:
    user, agent = str(uuid.uuid4()), str(uuid.uuid4())
    tasks([(TASK, user, agent)])
    answer = await _executor(user, agent)._handlers["get_full_task_result"]("b17e0e")
    assert answer.startswith("Invalid task_id format")
    assert "first 8+ hex characters" in answer


def test_the_run_context_asks_for_full_ids() -> None:
    block = format_run_context(run_id="r1", trigger_type="work_item")
    assert FULL_ID_RULE in block
    assert "never a shortened prefix" in FULL_ID_RULE
