"""A tool call never eats the closing window of a run (#4789).

Every tool tier is capped to the remaining wall-clock budget minus the closing
reserve, so a call cut by the deadline returns with time for one more model
turn; a call issued inside the window is answered unrun; a run entering the
window is told the time left once. A run far from its deadline is unchanged.
"""

from __future__ import annotations

import asyncio
import time

import app.tools.agent_loop as al
import pytest
from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.tools.base import (CallableToolExecutor, CompositeToolExecutor,
                            ToolCall, ToolDefinition)


class _OneToolThenAnswerLLM(BaseLLMProvider):
    """First call asks for ``slow_tool``, every later call answers; records each call."""

    provider_name = "stub"
    context_window = 100_000

    def __init__(self) -> None:
        self.calls: list[bool] = []

    async def chat(self, messages, tools=None, model=None, **kwargs):
        self.calls.append(bool(tools))
        if tools and len(self.calls) == 1:
            return ChatResponse(
                content="",
                model=model or "stub",
                tool_calls=[ToolCall(id="tc-1", name="slow_tool", arguments={})],
                stop_reason="tool_use",
            )
        return ChatResponse(content="state recorded, final answer", model=model or "stub")

    async def chat_stream(self, messages, **kwargs):
        yield ""

    async def embed(self, text, model=None):
        return [0.0]

    async def list_models(self):
        return []


def _executor(sleep: float, ran: list[float]) -> tuple[list[ToolDefinition], CompositeToolExecutor]:
    async def _slow() -> str:
        ran.append(time.monotonic())
        await asyncio.sleep(sleep)
        return "done"

    callable_exec = CallableToolExecutor()
    callable_exec.register("slow_tool", _slow)
    definitions = [ToolDefinition(name="slow_tool", description="slow")]
    composite = CompositeToolExecutor()
    composite.add_tools(definitions, callable_exec)
    return definitions, composite


def test_every_tier_is_capped_to_the_budget_minus_the_closing_reserve():
    reserve = al._closing_reserve_secs()
    assert reserve >= al._IN_LOOP_MIN_REMAINING_SECS + al._IN_LOOP_DEADLINE_RESERVE_SECS
    deadline = time.monotonic() + 353
    for name, declared in (("slow_tool", 0), ("consult_agent", 0), (al.WAIT_TOOL_NAME, 0), ("long_job", 3600)):
        assert al._tool_timeout_for(name, 300, deadline, declared) <= 353 - reserve


def test_far_from_the_deadline_nothing_changes():
    far = time.monotonic() + 100_000
    assert al._tool_timeout_for("slow_tool", 300, far) == 300
    assert al._tool_timeout_for("consult_agent", 300, far) == al._AGENT_TOOL_TIMEOUT
    assert al._closing_window_refusal("slow_tool", far) is None
    assert al._closing_window_refusal("slow_tool", None) is None


@pytest.mark.asyncio
async def test_a_tool_cut_by_the_deadline_leaves_a_real_model_turn(monkeypatch):
    """The cut call returns with at least the iteration minimum left: the next
    iteration is a model call with tools, not the backstop's pre-built fallback."""
    monkeypatch.setattr(al, "_IN_LOOP_MIN_REMAINING_SECS", 1)
    monkeypatch.setattr(al, "_IN_LOOP_DEADLINE_RESERVE_SECS", 0.5)
    ran: list[float] = []
    definitions, composite = _executor(30.0, ran)
    llm = _OneToolThenAnswerLLM()
    messages = [ChatMessage(role="user", content="do the thing")]
    deadline = time.monotonic() + 3.6
    response = await al.run_agent_loop(
        llm=llm,
        messages=messages,
        tools=definitions,
        executor=composite,
        max_iterations=3,
        progressive_tools=False,
        wall_clock_deadline=deadline,
    )

    assert ran, "the call started"
    cut = [m for m in messages if m.role == "tool" and "cut by the run's time budget" in (m.content or "")]
    assert len(cut) == 1
    assert llm.calls == [True, True], "a second in-loop model turn, not the backstop"
    assert response.content == "state recorded, final answer"
    assert not response.content.startswith(al.FORCED_ANSWER_TIMEOUT_MESSAGE)


@pytest.mark.asyncio
async def test_a_tool_issued_inside_the_closing_window_is_answered_unrun(monkeypatch):
    monkeypatch.setattr(al, "_IN_LOOP_MIN_REMAINING_SECS", 1)
    monkeypatch.setattr(al, "_IN_LOOP_DEADLINE_RESERVE_SECS", 0.5)
    ran: list[float] = []
    definitions, composite = _executor(30.0, ran)
    llm = _OneToolThenAnswerLLM()
    messages = [ChatMessage(role="user", content="do the thing")]
    started = time.monotonic()
    response = await al.run_agent_loop(
        llm=llm,
        messages=messages,
        tools=definitions,
        executor=composite,
        max_iterations=3,
        progressive_tools=False,
        # Over the iteration minimum (1 s), under the closing reserve + 1 s.
        wall_clock_deadline=time.monotonic() + 2.2,
    )

    assert ran == [], "the call never ran"
    refused = [m for m in messages if m.role == "tool" and (m.content or "").startswith("Not started:")]
    assert len(refused) == 1
    assert "kept for closing" in refused[0].content
    assert response.content == "state recorded, final answer"
    assert time.monotonic() - started < 2.2


@pytest.mark.asyncio
async def test_a_run_entering_its_closing_window_is_told_the_time_left(monkeypatch):
    monkeypatch.setattr(al, "_IN_LOOP_MIN_REMAINING_SECS", 1)
    monkeypatch.setattr(al, "_closing_reserve_secs", lambda: 1.0)
    ran: list[float] = []
    # 6.5 s budget (>= 6 x the reserve); the call ends with ~2.5 s left (< 3 x).
    definitions, composite = _executor(4.0, ran)
    llm = _OneToolThenAnswerLLM()
    messages = [ChatMessage(role="user", content="do the thing")]
    response = await al.run_agent_loop(
        llm=llm,
        messages=messages,
        tools=definitions,
        executor=composite,
        max_iterations=3,
        progressive_tools=False,
        wall_clock_deadline=time.monotonic() + 6.5,
    )

    nudges = [m for m in messages if m.role == "system" and "[SYSTEM - closing window]" in (m.content or "")]
    assert len(nudges) == 1
    assert "s of this run's time budget remain" in nudges[0].content
    assert response.content == "state recorded, final answer"


@pytest.mark.asyncio
async def test_a_run_far_from_its_deadline_gets_no_closing_nudge():
    ran: list[float] = []
    definitions, composite = _executor(0.0, ran)
    messages = [ChatMessage(role="user", content="do the thing")]
    await al.run_agent_loop(
        llm=_OneToolThenAnswerLLM(),
        messages=messages,
        tools=definitions,
        executor=composite,
        max_iterations=3,
        progressive_tools=False,
        wall_clock_deadline=time.monotonic() + 3600,
    )

    assert ran
    assert not any("[SYSTEM - closing window]" in (m.content or "") for m in messages)
    assert not any((m.content or "").startswith("Not started:") for m in messages if m.role == "tool")
