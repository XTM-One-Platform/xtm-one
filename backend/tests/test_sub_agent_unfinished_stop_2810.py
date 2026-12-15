"""A delegated task whose loop stopped before its work was done ends ``incomplete`` (#2810).

The loop breaker withdrawing the tools, a failure brake, the iteration cap, the
wall clock or the budget used to end the task ``completed``: only
``waiting_on_tasks`` gave ``incomplete``. These endings now end ``incomplete``
with the reason in ``metadata_json``, shown to the caller, and start no
wait-budget continuation; ``waiting_on_tasks`` keeps its continuation and a
natural end turn stays ``completed``.
"""

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from app.llm.base import ChatMessage
from app.services import sub_agent
from app.services.builtin_tools import build_sub_agent_tools
from app.services.parent_wake import (format_parent_wake_prompt,
                                      should_wake_parent)
from app.services.run_ledger import (LEDGER_KEY, NO_CONTINUATION_KEY,
                                     STOPPED_UNFINISHED_OUTCOME)
from app.services.sub_agent import unfinished_task_stop
from app.tools.base import ToolCall
from tests.test_run_ledger import (  # noqa: F401 - the fixture is used by name
    _LEDGER, _agentic_ai_available, _execute, _task_and_agent)

# --- Reading the loop's ending -------------------------------------------


def _breaker_transcript(refusals: int) -> list[ChatMessage]:
    messages = [
        ChatMessage(
            role="tool", content="[Loop breaker] Refused: ...", tool_call_id=f"c{i}", name="w", not_run="loop_breaker"
        )
        for i in range(refusals)
    ]
    messages.append(ChatMessage(role="system", content="stop", wind_down="tool_failure_brake"))
    return messages


def test_the_loop_breaker_withdrawing_the_tools_is_named():
    code, detail = unfinished_task_stop("end_turn", _breaker_transcript(4))

    assert code == "loop_breaker"
    assert detail == "tools withdrawn by the loop breaker after 4 refused repeated call(s)"


@pytest.mark.parametrize(
    ("stop_reason", "code", "detail"),
    [
        ("max_iterations", "max_iterations", "iteration cap reached"),
        ("deadline", "deadline", "wall-clock budget spent"),
        ("timeout", "timeout", "wall-clock budget spent"),
        ("budget_exhausted", "budget_exhausted", "run budget spent"),
    ],
)
def test_a_loop_limit_is_named(stop_reason, code, detail):
    assert unfinished_task_stop(stop_reason, []) == (code, detail)


def test_a_forced_final_answer_is_named():
    messages = [ChatMessage(role="system", content="answer now", wind_down="iteration_backstop")]

    assert unfinished_task_stop("end_turn", messages) == (
        "iteration_backstop",
        "forced final answer after the loop stopped",
    )


def test_a_failure_brake_without_loop_breaker_refusals_is_named():
    messages = [ChatMessage(role="system", content="stop", wind_down="rejected_work_brake")]

    assert unfinished_task_stop("max_iterations", messages)[0] == "rejected_work_brake"


@pytest.mark.parametrize(
    "stop_reason", ["end_turn", None, "waiting_on_tasks", "schema_violation", "output_invalid", "finalize_tool"]
)
def test_a_natural_end_or_a_waiting_loop_is_not_an_unfinished_stop(stop_reason):
    assert unfinished_task_stop(stop_reason, []) is None


# --- The terminal status of the task ------------------------------------


def _ends_with(stop_reason: str | None, transcript: list[ChatMessage] | None = None):
    async def _run(*_args, **kwargs):
        kwargs["loop_outcome_out"][LEDGER_KEY] = _LEDGER
        kwargs["loop_outcome_out"]["stop_reason"] = stop_reason
        kwargs["loop_outcome_out"]["pending_task_ids"] = []
        if kwargs.get("messages_out") is not None:
            kwargs["messages_out"].extend(transcript or [])
        return "I wrote nothing: every write was refused.", None

    return _run


@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_a_task_whose_tools_the_loop_breaker_withdrew_ends_incomplete():
    task, agent = _task_and_agent(flagged=True)
    task.metadata_json = {**task.metadata_json, "wait_continuation_depth": 0}

    create = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    with patch("app.services.sub_agent.create_sub_agent_task", new=create):
        await _execute(task, agent, _ends_with("end_turn", _breaker_transcript(3)))

    assert task.status == "incomplete"
    assert task.metadata_json["stop_reason"] == "loop_breaker"
    assert task.metadata_json["stop_detail"].startswith("tools withdrawn by the loop breaker after 3")
    assert task.metadata_json["outcome"] == STOPPED_UNFINISHED_OUTCOME
    # No wait-budget continuation for this ending, and an evaluation's wait is told so.
    create.assert_not_awaited()
    assert task.metadata_json[NO_CONTINUATION_KEY] is True


@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.parametrize("stop_reason", ["max_iterations", "deadline"])
@pytest.mark.asyncio
async def test_a_task_that_hit_its_iteration_cap_or_wall_clock_ends_incomplete(stop_reason):
    task, agent = _task_and_agent(flagged=False)

    create = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    with patch("app.services.sub_agent.create_sub_agent_task", new=create):
        await _execute(task, agent, _ends_with(stop_reason))

    assert task.status == "incomplete"
    assert task.metadata_json["stop_reason"] == stop_reason
    assert task.metadata_json["loop_stop_reason"] == stop_reason
    create.assert_not_awaited()


@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_a_task_ending_on_a_natural_end_turn_still_completes():
    task, agent = _task_and_agent(flagged=False)

    outcome, _seen = await _execute(task, agent, _ends_with("end_turn"))

    assert outcome.status == "completed"
    assert task.status == "completed"
    assert "stop_detail" not in task.metadata_json


@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_waiting_on_tasks_keeps_its_continuation():
    task, agent = _task_and_agent(flagged=False)
    task.metadata_json = {**task.metadata_json, "wait_continuation_depth": 0}

    async def _parks_on_a_live_child(*_args, **kwargs):
        kwargs["loop_outcome_out"][LEDGER_KEY] = _LEDGER
        kwargs["loop_outcome_out"]["stop_reason"] = "waiting_on_tasks"
        kwargs["loop_outcome_out"]["pending_task_ids"] = [str(uuid.uuid4())]
        return "still waiting", None

    create = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    with patch("app.services.sub_agent.create_sub_agent_task", new=create):
        await _execute(task, agent, _parks_on_a_live_child)

    assert task.status == "incomplete"
    assert task.metadata_json["stop_reason"] == "waiting_on_tasks"
    assert task.metadata_json.get("outcome") != STOPPED_UNFINISHED_OUTCOME
    assert create.await_args is not None


# --- What the caller reads ----------------------------------------------


def _stopped_result(task_id: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "run_id": None,
        "status": "incomplete",
        "result": "I wrote nothing: every write was refused.",
        "error": None,
        "partial": False,
        "stop_reason": "loop_breaker",
        "stop_detail": "tools withdrawn by the loop breaker after 3 refused repeated call(s)",
        "schema_errors": [],
        "result_file_ids": [],
    }


def _executor():
    _, executor = build_sub_agent_tools(
        db=SimpleNamespace(),
        user_id=str(uuid.uuid4()),
        parent_agent_id=str(uuid.uuid4()),
        handover_agents=[SimpleNamespace(id=uuid.uuid4(), name="Helper")],
    )
    return executor


@pytest.mark.asyncio
async def test_the_result_tools_show_why_the_task_stopped(monkeypatch):
    task_id = str(uuid.uuid4())

    async def _result(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return _stopped_result(task_id)

    async def _statuses(task_ids: Any, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            str(t): {
                "task_id": str(t),
                "status": "incomplete",
                "stop_detail": "tools withdrawn by the loop breaker after 3 refused repeated call(s)",
                "result_file_ids": [],
            }
            for t in task_ids
        }

    monkeypatch.setattr("app.services.sub_agent.get_task_result", _result)
    monkeypatch.setattr("app.services.sub_agent.get_task_statuses", _statuses)
    executor = _executor()

    summary = await executor.execute_tool(ToolCall(id="1", name="get_task_result", arguments={"task_ids": task_id}))
    full = await executor.execute_tool(ToolCall(id="2", name="get_full_task_result", arguments={"task_id": task_id}))
    status = await executor.execute_tool(ToolCall(id="3", name="check_task_status", arguments={"task_ids": task_id}))

    reason = "incomplete: tools withdrawn by the loop breaker after 3 refused repeated call(s)"
    assert reason in summary.content
    assert "still incomplete" not in summary.content
    assert full.content.startswith("Task incomplete: tools withdrawn by the loop breaker")
    assert "every write was refused" in full.content
    assert reason in status.content


def test_the_status_payload_names_the_reason_of_an_unfinished_task():
    task = SimpleNamespace(
        status="incomplete",
        metadata_json={"stop_reason": "max_iterations", "stop_detail": "iteration cap reached"},
    )

    assert sub_agent.task_stop_detail(task) == "iteration cap reached"
    assert sub_agent.task_stop_detail(SimpleNamespace(status="completed", metadata_json={})) is None
    waiting = SimpleNamespace(status="incomplete", metadata_json={"stop_reason": "waiting_on_tasks"})
    assert sub_agent.task_stop_detail(waiting) == "wait budget spent with background tasks still running"


# --- The parent hears of it ----------------------------------------------


def test_a_task_stopped_unfinished_wakes_its_parent_and_a_waiting_one_does_not():
    stopped = SimpleNamespace(
        conversation_id=uuid.uuid4(),
        status="incomplete",
        metadata_json={"outcome": STOPPED_UNFINISHED_OUTCOME},
    )
    waiting = SimpleNamespace(
        conversation_id=uuid.uuid4(),
        status="incomplete",
        metadata_json={"outcome": "wait_budget_exhausted"},
    )

    assert should_wake_parent(stopped) is True
    assert should_wake_parent(waiting) is False


def test_the_wake_prompt_names_the_reason():
    text = format_parent_wake_prompt(
        task_id="t-1",
        agent_name="Helper",
        terminal_status="incomplete",
        result_text="nothing written",
        stop_detail="iteration cap reached",
    )

    assert text.startswith("[Platform] Background task t-1 (Helper) stopped unfinished (iteration cap reached).")
    assert "nothing written" in text
