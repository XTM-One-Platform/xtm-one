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

"""A delegated run that fails after working keeps its log, counts its actions and is found by run id (#4781).

* ``run_agent_chat`` hands its log to ``messages_out`` on every exit: success, transfer, the
  context-overflow and 413 envelopes, the generic failure and the outer handler a cancellation
  (a caller's ``asyncio.wait_for`` timeout) reaches; one writer, called once;
* the delegated task's failure path records that log on its run, so ``get_run`` shows the calls
  and the ``run.failed`` event says ``actions: N``, ``acted: true``;
* the turn's trace is opened with the run it works for (``run_id=parent_run_id``);
* a run's root traces include a trace whose parent belongs to another run (the spawning run's
  trace), so ``inspect_agent_traces(trace_id=<run id>)`` finds a delegated child run's turn.
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.llm.base import ChatMessage
from app.services import platform_events as pe
from tests.test_run_ledger import (  # noqa: F401 - the fixture is used by name
    _agentic_ai_available,
    _execute,
    _task_and_agent,
)


def _source() -> str:
    from app.services import agent_chat

    return inspect.getsource(agent_chat.run_agent_chat)


def test_the_log_has_one_writer_called_on_every_exit() -> None:
    src = _source()
    assert src.count("messages_out.extend(messages)") == 1
    # success, transfer, context overflow, 413, generic failure, outer handler
    assert src.count("_fill_messages_out()") >= 6


def test_the_generic_failure_fills_the_log_before_it_reraises() -> None:
    src = _source()
    generic = src.index('await _refund_failed_turn("agent loop failure", exc)')
    assert "_fill_messages_out()" in src[generic - 400 : generic]


def test_a_cancellation_or_a_setup_failure_fills_the_log_too() -> None:
    src = _source()
    outer = src.index('await _refund_failed_turn("setup failure", exc, free=True)')
    tail = src[outer : outer + 600]
    assert tail.index("_fill_messages_out()") < tail.index("raise")


def test_the_turns_trace_names_the_run_it_works_for() -> None:
    src = _source()
    opened = src.index("trace_ctx = await trace_llm_call(")
    assert "run_id=parent_run_id" in src[opened : opened + 3000]


def _worked_then_failed(calls: int) -> Callable[..., Awaitable[tuple[str, None]]]:
    async def _run(*_args: Any, **kwargs: Any) -> tuple[str, None]:
        log = [ChatMessage(role="user", content="research the incident")]
        for i in range(calls):
            log.append(ChatMessage(role="tool", content="HTTP 500", tool_call_id=f"c{i}", name="lookup"))
        # What the fixed exception exit does before the re-raise.
        kwargs["messages_out"].extend(log)
        raise RuntimeError("provider HTTP 400")

    return _run


@pytest.mark.usefixtures("_agentic_ai_available")
@pytest.mark.asyncio
async def test_a_failed_delegated_task_holds_the_calls_it_made() -> None:
    task, agent = _task_and_agent(flagged=False)
    with patch("app.services.sub_agent.update_assignment_run", new=AsyncMock()):
        _outcome, seen = await _execute(task, agent, _worked_then_failed(16))  # type: ignore[no-untyped-call]

    assert task.status == "failed"
    # The list the task's failure handler records on its run (``chat_messages``).
    log = seen["messages_out"]
    assert sum(1 for m in log if getattr(m, "role", None) == "tool") == 16


def test_the_failed_event_counts_the_logged_calls() -> None:
    log = [{"role": "tool", "tool_call_id": f"c{i}", "content": "x"} for i in range(16)]
    data = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", actions=pe.actions_in_log(log))
    assert data["actions"] == 16 and data["acted"] is True
    idle = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", actions=pe.actions_in_log([]))
    assert idle["actions"] == 0 and idle["acted"] is False


def test_a_run_root_is_a_trace_whose_parent_is_another_runs() -> None:
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql

    from app.models.llm_trace import LLMTrace
    from app.services.builtin_tools import traces as traces_module

    statement = select(LLMTrace.id).where(traces_module._run_root_clause())
    sql = str(statement.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "parent_trace_id IS NULL" in sql
    assert "NOT (EXISTS" in sql and "assignment_run_id" in sql
