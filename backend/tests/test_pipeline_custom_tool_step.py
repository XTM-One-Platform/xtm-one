"""A pipeline step that is a custom tool runs for a signed-in user (#3278).

The turn runs through ``run_agent_chat`` and the real pipeline loader
(``_load_pipeline_tool_standalone`` -> ``_load_pipeline_tool_unbound``); only
the custom tool's own loading, the user's groups and variables are stubbed.
A signed-in user is what reaches the group lookup, the call that failed.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest

import app.services.agent_chat as agent_chat_mod
from app.llm.base import ChatResponse
from app.tools.base import ToolCall, ToolDefinition, ToolResult
from tests.test_agent_chat_evaluation import _run_turn_with_outcome
from tests.test_agent_chat_smoke import USER_ID, _agent, _FakeRedis

TOOL_ID = "00000000-0000-0000-0000-0000000000a1"
TOOL_NAME = "pipeline-tool"
TOOL_OUTPUT = "ECHO-1"
MODEL_ANSWER = "the answer"


def _step(stage: str) -> dict:
    """The agent field naming the custom tool as its *stage* step."""
    return {f"{stage}_tool_ref": {"source": "custom_tool", "tool_id": TOOL_ID, "tool_name": TOOL_NAME}}


class _CustomTool:
    """The custom tool's executor: answers a constant, records its calls."""

    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        return ToolResult(tool_call_id=call.id, content=TOOL_OUTPUT)


@contextlib.contextmanager
def _custom_tool(tool: _CustomTool) -> Iterator[AsyncMock]:
    """Loads *tool* as the custom tool and stubs the user's groups and variables.

    Yields the group lookup, which only a signed-in user reaches.
    """

    async def _load_custom_tools(_db, tool_ids, composite, **_kwargs):
        assert tool_ids == [TOOL_ID]
        definition = ToolDefinition(
            name=TOOL_NAME,
            description="",
            input_schema={"type": "object", "properties": {"input": {"type": "string"}}},
        )
        composite.add_tools([definition], tool)

    groups = AsyncMock(return_value=[])
    with (
        patch("app.services.builtin_tools.load_custom_tools", new=_load_custom_tools),
        patch("app.api.v1.helpers.get_user_group_ids", new=groups),
        patch("app.services.variable_resolver.load_variables", new=AsyncMock(return_value={})),
    ):
        yield groups


async def _llm_turn(stage: str, tool: _CustomTool) -> tuple[str, dict, AsyncMock]:
    """A signed-in user's turn on an LLM agent whose *stage* step is the custom tool."""

    async def _loop(**_kwargs):
        return ChatResponse(content=MODEL_ANSWER, model="fake-model", stop_reason="end_turn")

    with _custom_tool(tool) as groups:
        text, captured = await _run_turn_with_outcome(
            _loop,
            loop_outcome_out=None,
            trace_ctx={"trace": None, "local_spans": []},
            user_id=USER_ID,
            # Memory reads Redis, which the unit suite has not; the step does not need it.
            agent_overrides={**_step(stage), "memory_short_term_enabled": False},
        )
    return text, captured, groups


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare", "finalize"])
async def test_a_custom_tool_step_answers_a_skip_llm_turn(stage):
    tool = _CustomTool()
    with (
        _custom_tool(tool) as groups,
        patch("app.services.quota.check_agentic_quota", new=AsyncMock()),
        patch("app.services.quota.increment_agentic_usage", new=AsyncMock()),
        patch("app.core.redis.redis_client", new=AsyncMock(return_value=_FakeRedis())),
    ):
        text, _ = await agent_chat_mod.run_agent_chat(
            db=object(),  # type: ignore[arg-type]
            user_id=USER_ID,
            agent=_agent(skip_llm=True, **_step(stage)),  # type: ignore[arg-type]
            history=[],
            user_message="Go.",
        )

    assert text == TOOL_OUTPUT
    assert [call.arguments for call in tool.calls] == [{"input": "Go."}]
    groups.assert_awaited_once()
    assert groups.await_args.args[1] == uuid.UUID(USER_ID)


@pytest.mark.asyncio
async def test_a_custom_tool_prepare_step_feeds_an_llm_turn():
    tool = _CustomTool()
    text, captured, groups = await _llm_turn("prepare", tool)

    assert text == MODEL_ANSWER
    assert [call.arguments for call in tool.calls] == [{"input": "hello"}]
    assert any(TOOL_OUTPUT in str(message.content) for message in captured["messages"])
    groups.assert_awaited()


@pytest.mark.asyncio
async def test_a_custom_tool_finalize_step_replaces_an_llm_answer():
    tool = _CustomTool()
    text, _captured, groups = await _llm_turn("finalize", tool)

    assert text == TOOL_OUTPUT
    assert [call.arguments for call in tool.calls] == [{"input": MODEL_ANSWER}]
    groups.assert_awaited()
