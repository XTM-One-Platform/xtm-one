"""A finalize step replaces the text of an answer, never how its loop ended (#7033).

The turn used to rebuild its response around the finalize tool's text, so the
loop's stop reason and the tasks it still waited on were lost: a delegated run
cut by a timeout, or parked on its tasks, was recorded as a clean success. The
turn below runs through the real ``run_agent_chat`` with a scripted loop, and
what it hands back is given to the real delegated task.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.services.agent_chat as agent_chat_mod
from app.llm.base import ChatResponse
from app.services.platform_events import run_data
from app.services.structured_output import SCHEMA_VIOLATION_STOP_REASON
from app.services.sub_agent import WAITING_ON_TASKS_STOP_REASON
from app.tools.agent_loop import DEADLINE_STOP_REASON, TIMEOUT_STOP_REASON
from tests.test_agent_chat_evaluation import _run_turn_with_outcome
from tests.test_agent_chat_smoke import USER_ID
from tests.test_execution_deadline_bound import _run_task
from tests.test_pipeline_custom_tool_step import TOOL_OUTPUT, _custom_tool, _CustomTool, _step
from tests.test_run_ledger import (  # noqa: F401 - the fixture is used by name
    _agentic_ai_available,
    _db,
    _FakeSessionCM,
    _task_and_agent,
)

LOOP_TEXT = "what the loop returned"
PENDING_TASK_ID = "00000000-0000-0000-0000-0000000000b1"
WORKED = {"input_tokens": 1200, "output_tokens": 340}

with_and_without_finalize = pytest.mark.parametrize("finalize", [False, True], ids=["plain", "finalize"])


async def _turn(
    stop_reason: str,
    *,
    finalize: bool,
    content: str = LOOP_TEXT,
    usage: dict[str, int] | None = None,
    pending: list[str] | None = None,
    **agent_overrides: Any,
) -> tuple[str, dict[str, Any]]:
    """A turn whose loop ends on *stop_reason*: its text and what its caller reads."""

    async def _loop(**_kwargs: Any) -> ChatResponse:
        return ChatResponse(
            content=content,
            model="fake-model",
            usage=dict(WORKED if usage is None else usage),
            stop_reason=stop_reason,
            pending_task_ids=list(pending or []),
        )

    tool = _CustomTool()
    outcome: dict[str, Any] = {}
    with _custom_tool(tool):
        text, _captured = await _run_turn_with_outcome(
            _loop,
            loop_outcome_out=outcome,
            trace_ctx={"trace": None, "local_spans": []},
            user_id=USER_ID,
            # Memory reads Redis, which the unit suite has not.
            agent_overrides={
                **(_step("finalize") if finalize else {}),
                "memory_short_term_enabled": False,
                **agent_overrides,
            },
        )
    assert len(tool.calls) == int(finalize)
    if finalize:
        assert text == TOOL_OUTPUT
    return text, outcome


def _hands_back(text: str, outcome: dict[str, Any]) -> Callable[..., Awaitable[tuple[str, None]]]:
    async def _run(*_args: Any, **kwargs: Any) -> tuple[str, None]:
        kwargs["loop_outcome_out"].update(outcome)
        return text, None

    return _run


async def _delegated(text: str, outcome: dict[str, Any]) -> tuple[Any, dict[str, Any], AsyncMock]:
    """The task that delegated the turn, the ``run.completed`` payload of its run, its continuation."""
    from app.services.sub_agent import _execute_sub_agent_task

    task, agent = _task_and_agent(flagged=False)
    task.metadata_json = {"wait_continuation_depth": 0}
    written = AsyncMock()
    continuation = AsyncMock(return_value=None)
    with (
        patch("app.core.database.async_session", lambda: _FakeSessionCM(_db(task, agent))),
        patch("app.services.agent_chat.run_agent_chat", new=AsyncMock(side_effect=_hands_back(text, outcome))),
        patch("app.services.sub_agent._update_task_delegation", new=AsyncMock()),
        patch("app.services.sub_agent_files.write_task_result_file_ids", new=AsyncMock(return_value=True)),
        patch("app.services.sub_agent.publish_task_event", new=AsyncMock(), create=True),
        patch("app.services.sub_agent._schedule_parent_wake_if_needed", new=MagicMock()),
        patch("app.services.sub_agent.update_assignment_run", new=written),
        patch("app.services.sub_agent._spawn_wait_budget_continuation", new=continuation),
    ):
        await _execute_sub_agent_task(
            task_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
            target_agent_id=str(uuid.uuid4()),
            task_description="assess the week",
            assignment_run_id=str(uuid.uuid4()),
        )
    completed = [c for c in written.await_args_list if c.args[2:3] == ("completed",)]
    assert completed, "the linked run was never written"
    event = run_data(
        run_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        reason="completed",
        stop_reason=completed[-1].kwargs["stop_reason"],
    )
    return task, event, continuation


@with_and_without_finalize
@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.parametrize("stop_reason", [TIMEOUT_STOP_REASON, DEADLINE_STOP_REASON])
@pytest.mark.asyncio
async def test_a_run_cut_by_its_time_limit_is_not_a_clean_success(stop_reason: str, finalize: bool) -> None:
    text, outcome = await _turn(stop_reason, finalize=finalize)
    assert outcome["stop_reason"] == stop_reason
    assert outcome["deadline_stop_without_output"] is False

    task, event, continuation = await _delegated(text, outcome)

    assert task.status == "incomplete"
    assert event["stop_reason"] == stop_reason
    assert event["partial"] is True
    continuation.assert_not_awaited()


@with_and_without_finalize
@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_a_run_still_waiting_on_its_tasks_is_continued(finalize: bool) -> None:
    text, outcome = await _turn(WAITING_ON_TASKS_STOP_REASON, finalize=finalize, pending=[PENDING_TASK_ID])
    assert outcome["stop_reason"] == WAITING_ON_TASKS_STOP_REASON
    assert outcome["pending_task_ids"] == [PENDING_TASK_ID]

    task, event, continuation = await _delegated(text, outcome)

    assert task.status == "incomplete"
    assert event["partial"] is True
    [continued] = continuation.await_args_list
    assert continued.kwargs["pending_ids"] == [PENDING_TASK_ID]


@with_and_without_finalize
@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_a_deadline_with_no_model_output_fails_the_task(finalize: bool) -> None:
    text, outcome = await _turn(DEADLINE_STOP_REASON, finalize=finalize, usage={})
    assert outcome["deadline_stop_without_output"] is True

    ended, task = await _run_task(timeout_seconds=60, deadline_at=None, run_chat=_hands_back(text, outcome))

    assert ended.status == "failed"
    assert ended.error.startswith("Task stopped by its deadline before any model output")
    assert task.status == "failed"


@with_and_without_finalize
@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_a_natural_end_stays_a_clean_success(finalize: bool) -> None:
    text, outcome = await _turn("end_turn", finalize=finalize)
    assert outcome["stop_reason"] == "end_turn"
    assert outcome["pending_task_ids"] == []

    task, event, continuation = await _delegated(text, outcome)

    assert task.status == "completed"
    assert event["stop_reason"] is None
    assert event["partial"] is False
    continuation.assert_not_awaited()


@with_and_without_finalize
@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_an_answer_off_its_schema_stays_partial(finalize: bool) -> None:
    """The delivery check names the violation before the finalize step runs."""
    off_schema = '{"other": 1}'
    schema = {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"]}
    with patch.object(agent_chat_mod, "_reprompt_for_schema", new=AsyncMock(return_value=off_schema)):
        text, outcome = await _turn(
            "end_turn", finalize=finalize, content=off_schema, output_format="json", output_schema=schema
        )
    assert outcome["schema_errors"]
    assert outcome["stop_reason"] == SCHEMA_VIOLATION_STOP_REASON

    task, event, _continuation = await _delegated(text, outcome)

    assert task.metadata_json["partial"] is True
    assert event["stop_reason"] == SCHEMA_VIOLATION_STOP_REASON
    assert event["partial"] is True
