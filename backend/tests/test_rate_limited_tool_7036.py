# SPDX-License-Identifier: Apache-2.0

"""#7036: a provider's rate limit is not a failure of the tool.

A throttled turn keeps the tool's cooldown, adds nothing to the streak the
failure brake reads, and past its own bound withdraws that one tool.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

import app.tools.agent_loop as al
from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.services.assignment_engine import _inbox_release_reason
from app.services.sub_agent import unfinished_task_stop
from app.tools.base import (
    CallableToolExecutor,
    CompositeToolExecutor,
    ToolCall,
    ToolDefinition,
    is_rate_limit_error,
)

THROTTLED = "Error: Acme rate limit exceeded while trying to run the query. Wait a moment and try again."
FAILED = "Error: Acme rejected the query: unknown column."
QUOTING = "Error: no saved query matches 'rate limit'."


class _LLM(BaseLLMProvider):
    """Calls ``limited`` with the batch of its turn whenever offered, ``works`` otherwise."""

    provider_name = "stub"
    context_window = 100_000

    def __init__(self, batch: Callable[[int], list[str]], stop_after: int) -> None:
        self.offered: list[list[str]] = []
        self.limited_turns: list[int] = []
        self._batch = batch
        self._stop_after = stop_after

    async def chat(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        tools: list[ToolDefinition] | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        names = sorted(t.name for t in tools or [])
        step = len(self.offered)
        self.offered.append(names)
        if step >= self._stop_after or not names:
            return ChatResponse(content="Here is what I have.", model="stub")
        if "limited" in names:
            asked = [("limited", q) for q in self._batch(len(self.limited_turns))]
            self.limited_turns.append(step)
        else:
            asked = [("works", f"step {step}")]
        calls = [ToolCall(id=f"tc-{step}-{i}", name=n, arguments={"q": q}) for i, (n, q) in enumerate(asked)]
        return ChatResponse(content="", model="stub", tool_calls=calls, stop_reason="tool_use")

    async def chat_stream(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        tools: list[ToolDefinition] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        yield ""

    async def embed(self, text: str, model: str | None = None) -> list[float]:
        return [0.0]

    async def list_models(self) -> list[str]:
        return []


async def _run(
    batch: Callable[[int], list[str]], *, stop_after: int = 30
) -> tuple[_LLM, list[ChatMessage], list[str], ChatResponse]:
    """The loop over *batch*: the model stub, the transcript, the queries run, the response."""
    ran: list[str] = []

    async def _limited(q: str = "") -> str:
        ran.append(q)
        for word, answer in (("throttle", THROTTLED), ("fail", FAILED), ("quote", QUOTING)):
            if q.startswith(word):
                return answer
        return f"rows for {q}"

    async def _works(q: str = "") -> str:
        return f"tables for {q}"

    executor = CallableToolExecutor()
    executor.register("limited", _limited)
    executor.register("works", _works)
    definitions = [
        ToolDefinition(name="limited", description="Run a query"),
        ToolDefinition(name="works", description="List the tables"),
    ]
    composite = CompositeToolExecutor()
    composite.add_tools(definitions, executor)
    llm = _LLM(batch, stop_after)
    messages = [ChatMessage(role="user", content="run the report")]
    response = await al.run_agent_loop(
        llm=llm, messages=messages, tools=definitions, executor=composite, max_iterations=40, progressive_tools=False
    )
    return llm, messages, ran, response


def _system(messages: list[ChatMessage]) -> str:
    return "\n".join(m.content or "" for m in messages if m.role == "system")


def _wind_downs(messages: list[ChatMessage]) -> list[str]:
    return [m.wind_down for m in messages if m.role == "system" and m.wind_down]


@pytest.mark.asyncio
async def test_a_throttled_tool_is_withdrawn_alone_past_the_bound() -> None:
    llm, messages, ran, response = await _run(lambda turn: [f"throttle {turn}"])

    assert len(ran) == al._RATE_LIMITED_TURNS_MAX > al._TOOL_FAILURE_BRAKE_THRESHOLD
    gaps = [b - a for a, b in zip(llm.limited_turns, llm.limited_turns[1:], strict=False)]
    assert set(gaps) == {al._RATE_LIMIT_COOLDOWN_ITERS + 1}, "each throttle keeps its full cooldown"
    after = llm.offered[llm.limited_turns[-1] + 1 :]
    assert len(after) > al._RATE_LIMIT_COOLDOWN_ITERS + 1
    assert all("limited" not in names and "works" in names for names in after)
    assert response.content == "Here is what I have."

    said = _system(messages)
    assert "repeated tool failure" not in said and "parameters" not in said
    assert "The arguments are not the cause" in said
    assert _wind_downs(messages) == ["rate_limited_tool"]


@pytest.mark.asyncio
async def test_the_same_call_can_be_made_again_after_a_throttle() -> None:
    """The loop breaker holds no answer for a throttled call, so it never refuses the retry."""
    _, messages, ran, _ = await _run(lambda turn: ["throttle"])

    assert ran == ["throttle"] * al._RATE_LIMITED_TURNS_MAX
    assert not any(m.not_run for m in messages if m.role == "tool")
    assert "1 call(s) did not run" in al.rate_limit_withdrawals(messages)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("success_first", [True, False])
async def test_a_success_in_the_batch_is_progress_whatever_its_place(success_first: bool) -> None:
    def _batch(turn: int) -> list[str]:
        throttled = [f"throttle {turn}-{i}" for i in range(3)]
        return [f"ok {turn}", *throttled] if success_first else [*throttled, f"ok {turn}"]

    llm, messages, _, _ = await _run(_batch)

    assert len(llm.limited_turns) > al._RATE_LIMITED_TURNS_MAX
    assert _wind_downs(messages) == []


@pytest.mark.asyncio
async def test_throttled_turns_between_real_failures_neither_add_nor_clear() -> None:
    llm, messages, ran, _ = await _run(lambda turn: [f"{'throttle' if turn % 2 else 'fail'} {turn}"])

    failures = [q for q in ran if q.startswith("fail")]
    assert len(failures) == al._TOOL_FAILURE_BRAKE_THRESHOLD
    assert len(ran) == 2 * al._TOOL_FAILURE_BRAKE_THRESHOLD - 1
    assert _wind_downs(messages) == ["tool_failure_brake"]
    assert llm.offered[-1] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_first", [True, False])
async def test_a_turn_with_a_failure_and_a_throttle_is_one_failure(failure_first: bool) -> None:
    def _batch(turn: int) -> list[str]:
        batch = [f"fail {turn}", f"throttle {turn}"]
        return batch if failure_first else batch[::-1]

    llm, messages, _, _ = await _run(_batch)

    assert len(llm.limited_turns) == al._TOOL_FAILURE_BRAKE_THRESHOLD
    assert _wind_downs(messages) == ["tool_failure_brake"]


@pytest.mark.asyncio
async def test_an_error_that_quotes_a_rate_limit_still_brakes() -> None:
    llm, messages, _, _ = await _run(lambda turn: [f"quote {turn}"])

    assert len(llm.limited_turns) == al._TOOL_FAILURE_BRAKE_THRESHOLD
    assert _wind_downs(messages) == ["tool_failure_brake"]


@pytest.mark.asyncio
async def test_the_result_names_the_tool_and_what_did_not_run() -> None:
    _, messages, _, response = await _run(lambda turn: [f"throttle {turn}-{i}" for i in range(2)])

    (line,) = al.rate_limit_withdrawals(messages)
    assert line.startswith("'limited' withdrawn for the rest of the run")
    assert "10 call(s) did not run" in line and '"throttle 0-0"' in line and line.endswith("and 5 more")
    assert al.turn_wound_down(response, messages) == "rate_limited_tool"
    assert unfinished_task_stop("end_turn", messages) == ("rate_limited_tool", line)
    assert _inbox_release_reason(response, messages, []) == f"the run was wound down: rate_limited_tool; {line}"


def test_a_stop_of_the_whole_turn_is_named_before_a_withdrawn_tool() -> None:
    messages = [
        ChatMessage(role="system", content="x", wind_down="rate_limited_tool", wind_down_detail="'a' withdrawn"),
        ChatMessage(role="system", content="y", wind_down="tool_failure_brake"),
    ]
    ended = ChatResponse(content="", model="stub", stop_reason="end_turn")
    assert al.turn_wound_down(ended, messages) == "tool_failure_brake"
    code, detail = unfinished_task_stop("end_turn", messages) or ("", "")
    assert code == "tool_failure_brake" and detail.endswith("; 'a' withdrawn")


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (THROTTLED, True),
        ("Error: Acme access denied while trying to read x. Detail: You have exceeded a secondary rate limit.", True),
        ("Client error '429 Too Many Requests' for url 'https://api.example.test/x'", True),
        ('{"error": {"message": "Rate limit reached for requests"}}', True),
        ("Error: Acme rate limit exceeded while trying to search 'rate limit'. Try again in 5 seconds.", True),
        (QUOTING, False),
        ("Error: Acme resource not found while trying to search for rate limit pages.", False),
        ("Error: the edit does not match the file.\n    12 | raise TooManyRequests('too many requests')", False),
    ],
)
def test_a_rate_limit_counts_when_stated_not_when_quoted(content: str, expected: bool) -> None:
    assert is_rate_limit_error(content) is expected
