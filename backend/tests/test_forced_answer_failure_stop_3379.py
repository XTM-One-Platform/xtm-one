"""A forced final answer that never composed is not a clean end, and a delegated
run cut short says so on its record and its event (#3379).

Two holes let a run cut by its time limit pass for a success: the backstop
returned ``end_turn`` when its own synthesis call timed out while no loop limit
had been named, and a delegated task ended ``incomplete`` still wrote its
linked run with no ``stop_reason``, so ``run.completed`` said ``partial: false``.
"""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.services import sub_agent
from app.services.platform_events import run_data
from app.services.sub_agent import delegated_run_stop_reason
from app.tools.agent_loop import (_FORCED_FINAL_ANSWER, DEADLINE_STOP_REASON,
                                  FORCED_ANSWER_ERROR_MESSAGE,
                                  FORCED_ANSWER_TIMEOUT_MESSAGE,
                                  UNFINISHED_STOP_REASONS,
                                  _forced_failure_stop, run_agent_loop,
                                  unfinished_stop_reason)
from app.tools.base import (CallableToolExecutor, CompositeToolExecutor,
                            ToolDefinition)
from tests.test_run_ledger import (  # noqa: F401 - the fixture is used by name
    _LEDGER, _agentic_ai_available, _db, _FakeSessionCM, _task_and_agent)

# --- The loop: a forced answer whose call failed ends unfinished ----------


class _SilentThenFailingLLM(BaseLLMProvider):
    """Answers nothing in the loop, so it falls to the backstop with no limit
    named, then fails the forced-answer synthesis (``error`` raises, else times out)."""

    provider_name = "stub"
    context_window = 100_000

    def __init__(self, *, error: bool = False) -> None:
        self.error = error
        self.forced_calls = 0

    async def chat(self, messages, model=None, temperature=0.7, max_tokens=4096, tools=None, **kwargs):
        if any((m.content or "") == _FORCED_FINAL_ANSWER for m in messages):
            self.forced_calls += 1
            if self.error:
                raise RuntimeError("scripted forced-answer failure")
            raise TimeoutError("scripted forced-answer timeout")
        return ChatResponse(content="", model=model or "stub")

    async def chat_stream(self, messages, **kwargs):
        yield ""

    async def embed(self, text, model=None):
        return [0.0]

    async def list_models(self):
        return []


def _tools() -> tuple[list[ToolDefinition], CompositeToolExecutor]:
    async def _echo(i: int = 0) -> str:
        return f"echo-{i}"

    callable_exec = CallableToolExecutor()
    callable_exec.register("echo_tool", _echo)
    definitions = [ToolDefinition(name="echo_tool", description="Echo a value back")]
    composite = CompositeToolExecutor()
    composite.add_tools(definitions, callable_exec)
    return definitions, composite


async def _run(llm: _SilentThenFailingLLM, **kwargs) -> ChatResponse:
    definitions, executor = _tools()
    return await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="do the thing")],
        tools=definitions,
        executor=executor,
        max_iterations=10,
        progressive_tools=False,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_a_forced_answer_that_timed_out_with_no_limit_named_ends_on_timeout():
    llm = _SilentThenFailingLLM()

    response = await _run(llm)

    assert llm.forced_calls >= 1, "the backstop synthesis never ran"
    assert response.content.startswith(FORCED_ANSWER_TIMEOUT_MESSAGE)
    assert response.stop_reason == "timeout"
    assert unfinished_stop_reason(response) == "timeout"


@pytest.mark.asyncio
async def test_a_forced_answer_that_timed_out_under_a_wall_clock_ends_on_the_deadline():
    llm = _SilentThenFailingLLM()

    response = await _run(llm, wall_clock_deadline=time.monotonic() + 3600)

    assert llm.forced_calls >= 1
    assert response.stop_reason == DEADLINE_STOP_REASON
    assert unfinished_stop_reason(response) == DEADLINE_STOP_REASON


@pytest.mark.asyncio
async def test_a_forced_answer_that_errored_is_never_end_turn():
    llm = _SilentThenFailingLLM(error=True)

    response = await _run(llm)

    assert response.content.startswith(FORCED_ANSWER_ERROR_MESSAGE)
    assert response.stop_reason in UNFINISHED_STOP_REASONS


@pytest.mark.parametrize(
    ("failure", "deadline", "expected"),
    [
        (None, None, None),
        (None, 1.0, None),
        ("timeout", None, "timeout"),
        ("timeout", 1.0, DEADLINE_STOP_REASON),
        ("error", None, "timeout"),
        ("error", 1.0, "timeout"),
    ],
)
def test_the_stop_of_a_failed_synthesis(failure, deadline, expected):
    assert _forced_failure_stop(failure, deadline) == expected


# --- The delegated run: the task's ending reaches the run and its event ---


def _ends_with(stop_reason: str | None):
    async def _run(*_args, **kwargs):
        kwargs["loop_outcome_out"][sub_agent_ledger_key()] = _LEDGER
        kwargs["loop_outcome_out"]["stop_reason"] = stop_reason
        kwargs["loop_outcome_out"]["pending_task_ids"] = []
        return f"{FORCED_ANSWER_TIMEOUT_MESSAGE}\n\nPartial results:\n\n- 3 hosts", None

    return _run


def sub_agent_ledger_key() -> str:
    from app.services.run_ledger import LEDGER_KEY

    return LEDGER_KEY


async def _execute_linked(stop_reason: str | None):
    """Run a delegated task linked to a run, and capture what the run is written with."""
    from app.services.sub_agent import _execute_sub_agent_task

    task, agent = _task_and_agent(flagged=False)
    written = AsyncMock()
    with (
        patch("app.core.database.async_session", lambda: _FakeSessionCM(_db(task, agent))),
        patch("app.services.agent_chat.run_agent_chat", new=AsyncMock(side_effect=_ends_with(stop_reason))),
        patch("app.services.sub_agent._update_task_delegation", new=AsyncMock()),
        patch("app.services.sub_agent_files.write_task_result_file_ids", new=AsyncMock(return_value=True)),
        patch("app.services.sub_agent.publish_task_event", new=AsyncMock(), create=True),
        patch("app.services.sub_agent._schedule_parent_wake_if_needed", new=MagicMock()),
        patch("app.services.sub_agent.update_assignment_run", new=written),
        patch("app.services.sub_agent.create_sub_agent_task", new=AsyncMock()),
    ):
        await _execute_sub_agent_task(
            task_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
            target_agent_id=str(uuid.uuid4()),
            task_description="scan the estate",
            assignment_run_id=str(uuid.uuid4()),
        )
    completed = [c for c in written.await_args_list if c.args[2:3] == ("completed",)]
    return task, completed


@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.parametrize("stop_reason", ["timeout", DEADLINE_STOP_REASON])
@pytest.mark.asyncio
async def test_a_delegated_task_cut_by_its_time_limit_writes_the_reason_on_its_run(stop_reason):
    task, completed = await _execute_linked(stop_reason)

    assert task.status == "incomplete"
    assert completed, "the linked run was never written"
    assert completed[-1].kwargs["stop_reason"] == stop_reason
    assert delegated_run_stop_reason(task) == stop_reason
    assert delegated_run_stop_reason(task) in UNFINISHED_STOP_REASONS


@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_a_delegated_task_that_finished_writes_no_reason():
    task, completed = await _execute_linked("end_turn")

    assert task.status == "completed"
    assert completed, "the linked run was never written"
    assert completed[-1].kwargs["stop_reason"] is None
    assert delegated_run_stop_reason(task) is None


def test_the_run_reason_of_a_task():
    incomplete = SimpleNamespace(status="incomplete", metadata_json={"stop_reason": "deadline"})
    waiting = SimpleNamespace(status="incomplete", metadata_json={"stop_reason": "waiting_on_tasks"})
    partial = SimpleNamespace(status="completed", metadata_json={"partial": True, "stop_reason": "schema_violation"})
    done = SimpleNamespace(status="completed", metadata_json={"stop_reason": "deadline"})

    assert delegated_run_stop_reason(incomplete) == "deadline"
    assert delegated_run_stop_reason(waiting) == "waiting_on_tasks"
    assert delegated_run_stop_reason(partial) == "schema_violation"
    assert delegated_run_stop_reason(done) is None
    assert delegated_run_stop_reason(None) is None


class _Result:
    def __init__(self, run):
        self._run = run

    def scalar_one_or_none(self):
        return self._run


@pytest.mark.parametrize(("stop_reason", "partial"), [("deadline", True), ("timeout", True), (None, False)])
@pytest.mark.asyncio
async def test_the_delegated_run_event_carries_the_reason(stop_reason, partial):
    run = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        assignment_id=None,
        parent_run_id=uuid.uuid4(),
        trigger_context={},
        user_id=uuid.uuid4(),
        is_company_managed=False,
        status="running",
        stop_reason=None,
        result_summary=None,
        error=None,
        messages=None,
        completed_at=None,
    )
    db = SimpleNamespace(execute=AsyncMock(return_value=_Result(run)))
    snapshots: list = []

    def _snapshot(_db, snap_run, status, error, **_kwargs):
        snapshots.append(SimpleNamespace(stop_reason=snap_run.stop_reason, status=status))

    with (
        patch("app.services.sub_agent._publish_delegated_run_ended_after_commit", new=_snapshot),
        patch("app.services.sub_agent._record_delegated_run_roi", new=AsyncMock()),
        patch("app.services.sub_agent._delegated_task_prior_work", new=AsyncMock(return_value=None)),
    ):
        await sub_agent.update_assignment_run(db, str(run.id), "completed", stop_reason=stop_reason)

    assert run.stop_reason == stop_reason
    assert snapshots and snapshots[0].stop_reason == stop_reason
    payload = run_data(run_id=run.id, agent_id=run.agent_id, reason="completed", stop_reason=snapshots[0].stop_reason)
    assert payload["partial"] is partial
    assert payload["stop_reason"] == stop_reason


@pytest.mark.asyncio
async def test_a_caller_that_names_no_reason_leaves_the_run_alone():
    run = SimpleNamespace(
        id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        status="running",
        stop_reason="deadline",
        result_summary=None,
        error=None,
        messages=None,
        completed_at=None,
    )
    db = SimpleNamespace(execute=AsyncMock(return_value=_Result(run)))

    await sub_agent.update_assignment_run(db, str(run.id), "completed")

    assert run.stop_reason == "deadline"
