"""A tool ``load_tools`` reveals reaches Claude without changing the cached prefix (#6463)."""

import copy
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import anthropic
import httpx
import pytest

from app.llm import tool_references
from app.llm.anthropic_provider import AnthropicProvider
from app.llm.base import ChatMessage
from app.llm.gateway_provider import FiligranGatewayProvider
from app.llm.identity import _llm_caller, set_llm_caller
from app.services import turn_checkpoint
from app.services.builtin_tools.prompting import serialize_messages
from app.tools import agent_loop as al
from app.tools.base import CallableToolExecutor, CompositeToolExecutor, ToolCall, ToolDefinition
from app.tools.tool_gating import LOAD_TOOLS_TOOL_NAME, ToolGate, build_tool_gate

MODEL = "claude-opus-5-6"
NOTION = [f"notion_tool_{i}" for i in range(18)]


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    tool_references._refused_until.clear()
    token = _llm_caller.set(None)
    yield
    _llm_caller.reset(token)
    tool_references._refused_until.clear()


def _tool(name: str, source: str = "") -> ToolDefinition:
    return ToolDefinition(
        name=name, description=name, input_schema={"type": "object", "properties": {}}, source=source or "builtin"
    )


CORE = [_tool("lookup"), _tool(LOAD_TOOLS_TOOL_NAME)]
REVEALED = [_tool(name, "integration:notion") for name in NOTION[:2]]


def _conversation(*, notes: bool = False, content: str = "Loaded 2 tool(s).") -> list[ChatMessage]:
    call = ToolCall(id="c1", name=LOAD_TOOLS_TOOL_NAME, arguments={"groups": ["integration:notion"]})
    return [
        ChatMessage(role="system", content="You are helpful."),
        ChatMessage(role="user", content="search my notion"),
        ChatMessage(role="assistant", tool_calls=[call]),
        ChatMessage(
            role="tool",
            content=content,
            tool_call_id="c1",
            name=LOAD_TOOLS_TOOL_NAME,
            tool_reveal={"tools": NOTION[:2], "notes": notes},
        ),
    ]


def _answer(*blocks: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        content=list(blocks),
        stop_reason="tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn",
        model=MODEL,
        usage=SimpleNamespace(input_tokens=1, output_tokens=1),
    )


def _text(text: str = "done") -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _use(call_id: str, name: str, **arguments: Any) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=call_id, name=name, input=arguments)


def _anthropic(*outcomes: Any) -> tuple[AnthropicProvider, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []
    pending = list(outcomes)

    async def create(**kwargs: Any) -> Any:
        sent.append(copy.deepcopy(kwargs))
        outcome = pending.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    provider = AnthropicProvider(api_key="test-key")
    provider.client = MagicMock()
    provider.client.messages.create = create
    return provider, sent


def _refusal(message: str) -> anthropic.BadRequestError:
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    response = httpx.Response(400, json=body, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    return anthropic.BadRequestError(message, response=response, body=body)


def _gateway(sent: list[dict[str, Any]], *answers: httpx.Response, marked: bool = True) -> FiligranGatewayProvider:
    pending = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            entry = {"id": MODEL, "object": "model", "created": 0, "owned_by": "anthropic", "types": ["chat"]}
            return httpx.Response(
                200, json={"object": "list", "data": [entry | ({"tool_references": True} if marked else {})]}
            )
        sent.append(json.loads(request.content))
        if pending:
            return pending.pop(0)
        choice = {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        usage = {"prompt_tokens": 1, "completion_tokens": 1}
        return httpx.Response(
            200,
            json={
                "id": "1",
                "object": "chat.completion",
                "created": 1,
                "model": MODEL,
                "choices": [choice],
                "usage": usage,
            },
        )

    set_llm_caller(uuid.uuid4(), "alice@example.com")
    return FiligranGatewayProvider(
        api_key="http://gateway.local:8080",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _name(tool: dict[str, Any]) -> str:
    return str(tool.get("name") or tool["function"]["name"])


def _loaded(request: dict[str, Any]) -> str:
    """The bytes of the tools in the cached prefix, breakpoint included."""
    return json.dumps([t for t in request["tools"] if not t.get("defer_loading")])


def _deferred(request: dict[str, Any]) -> list[str]:
    return [_name(t) for t in request["tools"] if t.get("defer_loading")]


def _references(*names: str) -> list[dict[str, Any]]:
    return [{"type": "tool_reference", "tool_name": name} for name in names]


async def _run_loop(llm: AnthropicProvider, messages: list[ChatMessage]) -> list[str]:
    executed: list[str] = []

    def handler(name: str) -> Callable[..., Awaitable[str]]:
        async def run(**_arguments: Any) -> str:
            executed.append(name)
            return "found"

        return run

    tools = [_tool("lookup"), *(_tool(name, "integration:notion") for name in NOTION)]
    calls = CallableToolExecutor()
    for tool in tools:
        calls.register(tool.name, handler(tool.name))
    executor = CompositeToolExecutor()
    executor.add_tools(tools, calls)
    await al.run_agent_loop(
        llm=llm,
        messages=messages,
        tools=executor.all_tools,
        executor=executor,
        model=MODEL,
        max_iterations=6,
        progressive_tools=True,
    )
    return executed


async def test_the_prefix_is_byte_identical_across_load_tools_in_the_agent_loop() -> None:
    load = _use("c1", LOAD_TOOLS_TOOL_NAME, groups=["integration:notion"])
    provider, sent = _anthropic(_answer(load), _answer(_use("c2", NOTION[3])), _answer(_text()))
    messages = [ChatMessage(role="system", content="You are helpful."), ChatMessage(role="user", content="search")]

    assert await _run_loop(provider, messages) == [NOTION[3]]

    before, after, last = sent
    assert _deferred(before) == []
    assert sorted(_deferred(after)) == sorted(_deferred(last)) == sorted(NOTION)
    assert _loaded(before) == _loaded(after) == _loaded(last)
    assert before["system"] == after["system"] == last["system"]
    # Every earlier message is unchanged too: only new content is written.
    assert after["messages"][: len(before["messages"])] == before["messages"]
    assert last["messages"][: len(after["messages"])] == after["messages"]
    result = after["messages"][-1]["content"]
    assert [part["tool_name"] for part in result[0]["content"]] == NOTION
    assert len(result) == 1


async def test_the_prefix_is_byte_identical_across_load_tools_on_the_gateway() -> None:
    sent: list[dict[str, Any]] = []
    provider = _gateway(sent)
    messages = _conversation()
    await provider.chat(messages[:2], tools=CORE, model=MODEL)
    await provider.chat(messages, tools=[*CORE, *REVEALED], model=MODEL)

    before, after = sent
    assert _loaded(before) == _loaded(after)
    assert before["messages"][0] == after["messages"][0]
    assert _deferred(after) == NOTION[:2]
    assert after["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": _references(*NOTION[:2])}


async def test_a_gateway_that_does_not_mark_the_model_gets_todays_shape() -> None:
    sent: list[dict[str, Any]] = []
    await _gateway(sent, marked=False).chat(_conversation(), tools=[*CORE, *REVEALED], model=MODEL)
    assert _deferred(sent[0]) == []
    assert sent[0]["messages"][-1]["content"] == "Loaded 2 tool(s)."
    assert "cache_control" in sent[0]["tools"][-1]


@pytest.mark.parametrize("model", ["claude-3-5-sonnet-20241022", "claude-sonnet-4-20250514", "claude-opus-4-1"])
async def test_an_older_claude_gets_todays_shape(model: str) -> None:
    provider, sent = _anthropic(_answer(_text()))
    await provider.chat(_conversation(), tools=[*CORE, *REVEALED], model=model)
    assert _deferred(sent[0]) == []
    assert sent[0]["messages"][-1]["content"][0]["content"] == "Loaded 2 tool(s)."


@pytest.mark.parametrize(
    ("model", "takes"),
    [
        ("claude-sonnet-4-5-20250929", True),
        ("claude-haiku-4-5", True),
        ("claude-opus-4-8", True),
        ("claude-fable-5-1", True),
        ("claude-opus-4", False),
        ("claude-3-haiku-20240307", False),
        ("gpt-6", False),
        ("gemini-3.8-flash", False),
        (None, False),
    ],
)
def test_which_models_take_references(model: str | None, takes: bool) -> None:
    assert tool_references.takes_tool_references(model) is takes


async def test_what_the_model_must_still_read_follows_the_results() -> None:
    """The API refuses text beside a reference in one result."""
    messages = _conversation(notes=True, content="Unknown group(s) ignored: jira.")
    messages[2].tool_calls = [*(messages[2].tool_calls or []), ToolCall(id="c2", name="lookup", arguments={})]
    messages.append(ChatMessage(role="tool", content="found", tool_call_id="c2", name="lookup"))

    provider, sent = _anthropic(_answer(_text()))
    await provider.chat(messages, tools=[*CORE, *REVEALED], model=MODEL)
    results = sent[0]["messages"][-1]["content"]
    assert [block["type"] for block in results] == ["tool_result", "tool_result", "text"]
    assert results[0]["content"] == _references(*NOTION[:2])
    assert results[2]["text"] == "Unknown group(s) ignored: jira."

    wire: list[dict[str, Any]] = []
    await _gateway(wire).chat(messages, tools=[*CORE, *REVEALED], model=MODEL)
    assert [m["role"] for m in wire[0]["messages"][-3:]] == ["tool", "tool", "user"]
    assert wire[0]["messages"][-1]["content"] == "Unknown group(s) ignored: jira."


async def test_a_refusal_is_sent_again_without_references_and_remembered() -> None:
    refusal = _refusal("messages.2.content.0.tool_result.content.0: tool_reference is not supported")
    provider, sent = _anthropic(refusal, _answer(_text()), _answer(_text()))
    tools = [*CORE, *REVEALED]
    assert (await provider.chat(_conversation(), tools=tools, model=MODEL)).content == "done"
    refused, retried = sent
    assert _deferred(refused) == NOTION[:2]
    assert _deferred(retried) == []
    assert [_name(t) for t in retried["tools"]] == [t.name for t in tools]
    text = retried["messages"][-1]["content"][0]["content"]
    assert isinstance(text, str) and all(name in text for name in NOTION[:2])
    # The next request does not pay for the refusal again.
    await provider.chat(_conversation(), tools=tools, model=MODEL)
    assert _deferred(sent[2]) == []


async def test_another_refusal_is_not_taken_for_one_of_references() -> None:
    provider, sent = _anthropic(_refusal("max_tokens: too large"))
    with pytest.raises(anthropic.BadRequestError):
        await provider.chat(_conversation(), tools=[*CORE, *REVEALED], model=MODEL)
    assert len(sent) == 1
    assert not tool_references._refused_until


async def test_a_gateway_refusal_is_sent_again_without_references() -> None:
    sent: list[dict[str, Any]] = []
    refusal = httpx.Response(400, json={"error": {"message": "unsupported content block: tool_reference"}})
    provider = _gateway(sent, refusal)
    answer = await provider.chat(_conversation(), tools=[*CORE, *REVEALED], model=MODEL)
    assert answer.content == "ok"
    assert [_deferred(request) for request in sent] == [NOTION[:2], []]
    assert isinstance(sent[1]["messages"][-1]["content"], str)


async def test_a_revealed_tool_stays_callable_once_its_result_is_cleared() -> None:
    messages = _conversation(content="x" * 20_000)
    messages.append(ChatMessage(role="assistant", tool_calls=[ToolCall(id="c2", name="lookup", arguments={})]))
    messages.append(ChatMessage(role="tool", content="y" * 20_000, tool_call_id="c2", name="lookup"))
    assert al._clear_stale_tool_results(messages, 1_000) > 0
    assert messages[3].content.startswith("[Earlier load_tools result")

    provider, sent = _anthropic(_answer(_text()))
    await provider.chat(messages, tools=[*CORE, *REVEALED], model=MODEL)
    assert _deferred(sent[0]) == NOTION[:2]
    assert sent[0]["messages"][2]["content"][0]["content"] == _references(*NOTION[:2])


async def test_a_revealed_tool_is_sent_up_front_once_compaction_dropped_its_result() -> None:
    provider, sent = _anthropic(_answer(_text()))
    summary = [ChatMessage(role="user", content="Summary of the conversation so far.")]
    await provider.chat(summary, tools=[*CORE, *REVEALED], model=MODEL)
    assert _deferred(sent[0]) == []
    assert [_name(t) for t in sent[0]["tools"]] == ["lookup", LOAD_TOOLS_TOOL_NAME, *NOTION[:2]]


async def test_an_evicted_tool_is_not_referenced() -> None:
    """The API refuses a reference to a tool the request does not carry."""
    provider, sent = _anthropic(_answer(_text()))
    await provider.chat(_conversation(), tools=[*CORE, REVEALED[0]], model=MODEL)
    assert sent[0]["messages"][-1]["content"][0]["content"] == _references(NOTION[0])


def test_one_tool_is_never_deferred() -> None:
    assert tool_references.plan_references(_conversation(), REVEALED, "anthropic", MODEL) == {}


def test_a_tool_loaded_twice_is_referenced_once() -> None:
    messages = [*_conversation(), *_conversation()[2:]]
    plan = tool_references.plan_references(messages, [*CORE, *REVEALED], "anthropic", MODEL)
    assert plan == {id(messages[3]): NOTION[:2]}


def test_the_reveal_survives_storage() -> None:
    reveal = {"tools": NOTION[:2], "notes": False}
    entries = turn_checkpoint._entries(_conversation())
    assert json.loads(json.dumps(entries))[-1]["tool_reveal"] == reveal
    assert serialize_messages(_conversation())[-1]["tool_reveal"] == reveal


def _gate() -> ToolGate:
    gate = build_tool_gate(
        [_tool("lookup"), *(_tool(name, "integration:notion") for name in NOTION)],
        enabled=True,
        min_tools=1,
    )
    assert gate is not None
    return gate


def test_an_earlier_turns_reveal_is_restored_from_history() -> None:
    messages = _conversation()
    messages[-1].tool_reveal = None  # as read back from the database
    gate = _gate()
    gate.preload_from_transcript(messages)
    gate.restore_reveals(messages)
    assert messages[-1].tool_reveal == {"tools": NOTION, "notes": True}


def test_a_group_declared_up_front_is_not_restored() -> None:
    messages = _conversation()
    messages[-1].tool_reveal = None
    gate = _gate()
    gate.preload_from_transcript(messages)
    gate.restore_reveals(messages, gate.preload_groups(["integration:notion"]))
    assert messages[-1].tool_reveal is None


def test_an_unknown_group_in_history_restores_nothing() -> None:
    messages = _conversation()
    (call,) = messages[2].tool_calls or []
    call.arguments = {"groups": ["integration:gone", 3], "tools": None}
    messages[-1].tool_reveal = None
    gate = _gate()
    gate.restore_reveals(messages)
    assert messages[-1].tool_reveal is None


async def test_a_referenced_tool_keeps_the_gateway_thinking_blocks() -> None:
    """A deferred tool is not part of the history a block is bound to (#6478)."""
    block = {"type": "thinking", "thinking": "Load Notion.", "signature": "sig=="}
    call = {"id": "c1", "type": "function", "function": {"name": LOAD_TOOLS_TOOL_NAME, "arguments": "{}"}}
    message = {"role": "assistant", "content": None, "tool_calls": [call], "thinking_blocks": [block]}
    answer = {
        "id": "1",
        "object": "chat.completion",
        "created": 1,
        "model": MODEL,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }
    sent: list[dict[str, Any]] = []
    provider = _gateway(sent, httpx.Response(200, json=answer))
    messages = _conversation()
    response = await provider.chat(messages[:2], tools=CORE, model=MODEL)
    messages[2].tool_calls = response.tool_calls
    messages[2]._provider_extra = response._provider_extra

    await provider.chat(messages, tools=[*CORE, *REVEALED], model=MODEL)

    assert sent[-1]["messages"][2]["thinking_blocks"] == [block]
