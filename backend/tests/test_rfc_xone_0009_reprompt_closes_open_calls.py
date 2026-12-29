"""RFC-XONE-0009: the corrective re-prompt answers every open tool call (#6432).

A provider rejects a message list in which a tool call has no result right
after it. The corrective call of a chat turn and of a run replays the loop's
messages, so an open call from an exit that left one must be closed first.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.tools.base import ToolCall


def _helper():
    from app.tools.agent_loop import close_open_tool_calls

    return close_open_tool_calls


def _assistant_calls(*calls: tuple[str, str]) -> ChatMessage:
    return ChatMessage(
        role="assistant",
        content="",
        tool_calls=[ToolCall(id=cid, name=name, arguments={}) for cid, name in calls],
    )


class _StrictProviderLLM(BaseLLMProvider):
    """Stub that rejects a list where a tool call lacks its result, as the provider does.

    Every call of an assistant message must have a tool result directly after
    that message, in call order. Records the lists it accepted.
    """

    provider_name = "stub"
    context_window = 100_000

    def __init__(self, answer: str = '{"ok": true}') -> None:
        self._answer = answer
        self.sent: list[list[ChatMessage]] = []

    async def chat(self, messages, model=None, tools=None, **kwargs):
        _reject_open_calls(messages)
        self.sent.append(list(messages))
        return ChatResponse(content=self._answer, model="m", usage={"input_tokens": 1, "output_tokens": 1})

    async def chat_stream(self, messages, **kwargs):
        yield ""

    async def embed(self, text, model=None):
        return [0.0]

    async def list_models(self):
        return []


def _reject_open_calls(messages: list[ChatMessage]) -> None:
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.role == "assistant" and message.tool_calls:
            for offset, call in enumerate(message.tool_calls, start=1):
                follower = messages[index + offset] if index + offset < len(messages) else None
                if follower is None or follower.role != "tool" or follower.tool_call_id != call.id:
                    raise ValueError(f"tool_use ids were found without tool_result: {call.id}")
            index += len(message.tool_calls)
        index += 1


def _open_turn() -> list[ChatMessage]:
    """A chat history that ends on an assistant tool call with no result."""
    return [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="look it up"),
        _assistant_calls(("call_1", "search")),
    ]


def test_rfc_xone_0009_tst_001_chat_reprompt_closes_open_tool_call():
    from app.services.agent_chat import _reprompt_for_schema

    llm = _StrictProviderLLM(answer='{"fixed": true}')
    counted: list[Any] = []
    loop_kwargs = {"llm": llm, "messages": _open_turn(), "model": "m", "max_tokens": 100}

    answer = asyncio.run(
        _reprompt_for_schema(loop_kwargs, None, lambda usage, model: counted.append(usage), "fix it", "{bad")
    )

    assert answer == '{"fixed": true}'
    sent = llm.sent[0]
    tool_results = [m for m in sent if m.role == "tool"]
    assert [m.tool_call_id for m in tool_results] == ["call_1"]
    assert sent[-1].content == "fix it"


def test_rfc_xone_0009_tst_002_run_reprompt_closes_open_tool_call():
    from app.services.assignment_engine import _reprompt_run_for_schema

    llm = _StrictProviderLLM(answer='{"fixed": true}')
    usage: list[tuple[dict, str | None]] = []
    loop_kwargs = {"llm": llm, "messages": _open_turn(), "model": "m", "max_tokens": 100}

    answer = asyncio.run(_reprompt_run_for_schema(loop_kwargs, usage, "fix it", "{bad"))

    assert answer == '{"fixed": true}'
    sent = llm.sent[0]
    assert [m.tool_call_id for m in sent if m.role == "tool"] == ["call_1"]
    assert sent[-1].content == "fix it"


def test_rfc_xone_0009_tst_003_close_open_tool_calls_is_pure():
    close = _helper()

    # Nothing open: the output equals the input, and the input list is not changed.
    closed_turn = [
        ChatMessage(role="user", content="hi"),
        _assistant_calls(("call_1", "search")),
        ChatMessage(role="tool", content="found", tool_call_id="call_1", name="search"),
        ChatMessage(role="assistant", content="done"),
    ]
    before = list(closed_turn)
    assert close(closed_turn) == closed_turn
    assert closed_turn == before

    # Open: a new list, the input untouched, the placeholder names the call and says it did not run.
    open_turn = _open_turn()
    snapshot = list(open_turn)
    result = close(open_turn)

    assert result is not open_turn
    assert open_turn == snapshot
    placeholder = result[-1]
    assert placeholder.role == "tool"
    assert placeholder.tool_call_id == "call_1"
    assert placeholder.name == "search"
    assert placeholder.content == "The search call was not run: the turn ended before its result."


def test_rfc_xone_0009_tst_005_several_open_calls_each_get_a_result():
    close = _helper()

    turn = [
        ChatMessage(role="user", content="do two things"),
        _assistant_calls(("call_a", "search"), ("call_b", "fetch")),
    ]
    result = close(turn)

    # Results follow the assistant message directly, one per call, in call order.
    assert [(m.role, m.tool_call_id, m.name) for m in result[2:]] == [
        ("tool", "call_a", "search"),
        ("tool", "call_b", "fetch"),
    ]
    assert len(result) == 4


def test_rfc_xone_0009_tst_004_failed_reprompt_still_delivers_first_unmarked():
    """AC-006: a corrective call that raises delivers the first answer, unmarked, as today."""
    import json

    from app.services.structured_output import (
        CORRECTIVE_NO_ANSWER,
        deliver_json_answer_checked_in_thread,
        deliver_json_answer_with_contract,
    )

    schema = {"type": "object", "required": ["verdict"], "properties": {"verdict": {"type": "string"}}}
    answer = '{"other": 1}'

    async def _raising_reprompt(corrective: str, first_answer: str) -> str | None:
        raise RuntimeError("provider 400")

    first = asyncio.run(deliver_json_answer_checked_in_thread(answer, "json", schema, log_context="tst-004"))
    delivery = asyncio.run(
        deliver_json_answer_with_contract(answer, "json", schema, log_context="tst-004", reprompt=_raising_reprompt)
    )

    assert json.loads(delivery.content) == {"other": 1}
    assert delivery.schema_errors, "the first answer is still off its schema"
    assert delivery.reprompted is True
    assert delivery.stop_reason == first.stop_reason, "the answer keeps its own stop reason, unmarked"
    assert delivery.corrective is not None
    assert delivery.corrective["outcome"] == CORRECTIVE_NO_ANSWER
    assert delivery.corrective["kept"] == "first"
