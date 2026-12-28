# SPDX-License-Identifier: Apache-2.0

"""#7108: a tool that cools down leaves the cached conversation as it was sent.

Where the model takes tool references the tool stays in the request and the loop
refuses its calls; every other provider still gets a list without it.
"""

import itertools
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import app.tools.agent_loop as al
from app.llm import tool_references
from app.llm.base import BaseLLMProvider, ChatMessage, provider_takes_tool_references
from app.llm.identity import _llm_caller
from app.llm.router import FailoverLLMProvider
from app.services import langfuse_tracing
from app.tools.base import CallableToolExecutor, CompositeToolExecutor
from app.tools.tool_gating import LOAD_TOOLS_TOOL_NAME
from tests.test_tool_references import (
    MODEL,
    NOTION,
    _answer,
    _anthropic,
    _deferred,
    _gateway,
    _loaded,
    _name,
    _text,
    _tool,
    _use,
)

FORBIDDEN = "Error: 403 Forbidden. You do not have permission to read this workspace."
THROTTLED = "Error: Notion rate limit exceeded while trying to search. Wait a moment and try again."
OLDER = "claude-opus-4-1"
TOOL = NOTION[3]


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    tool_references._refused_until.clear()
    token = _llm_caller.set(None)
    yield
    _llm_caller.reset(token)
    tool_references._refused_until.clear()


async def _run(
    llm: BaseLLMProvider, answers: dict[str, list[str]], *, model: str = MODEL, gated: bool = True, **loop: Any
) -> tuple[list[str], list[ChatMessage]]:
    """The loop over tools that give *answers* in turn, then "found": the calls run and the transcript."""
    ran: list[str] = []

    def handler(name: str) -> Any:
        async def run(**_arguments: Any) -> str:
            ran.append(name)
            pending = answers.get(name)
            return pending.pop(0) if pending else "found"

        return run

    tools = [_tool("lookup"), *(_tool(name, "integration:notion") for name in NOTION)]
    calls = CallableToolExecutor()
    for tool in tools:
        calls.register(tool.name, handler(tool.name))
    executor = CompositeToolExecutor()
    executor.add_tools(tools, calls)
    messages = [ChatMessage(role="system", content="You are helpful."), ChatMessage(role="user", content="search")]
    await al.run_agent_loop(
        llm=llm,
        messages=messages,
        tools=executor.all_tools,
        executor=executor,
        model=model,
        max_iterations=40,
        progressive_tools=gated,
        **loop,
    )
    return ran, messages


def _load() -> SimpleNamespace:
    return _answer(_use("c0", LOAD_TOOLS_TOOL_NAME, groups=["integration:notion"]))


def _lookups(count: int) -> list[SimpleNamespace]:
    return [_answer(_use(f"l{i}", "lookup", q=str(i))) for i in range(count)]


def _assert_append_only(sent: list[dict[str, Any]]) -> None:
    for before, after in itertools.pairwise(sent):
        assert _loaded(before) == _loaded(after)
        assert _deferred(before) == _deferred(after)
        assert before.get("system") == after.get("system")
        # A cache breakpoint moves to the newest message; it is not content.
        earlier, later = (_plain(request["messages"]) for request in (before, after))
        assert later[: len(earlier)] == earlier


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if k != "cache_control"}
    return [_plain(v) for v in value] if isinstance(value, list) else value


def _refusals(messages: list[ChatMessage]) -> list[str]:
    return [m.content or "" for m in messages if m.not_run == "cooldown"]


@pytest.mark.parametrize("answer", [FORBIDDEN, THROTTLED])
async def test_a_refused_loaded_tool_leaves_the_prefix_unchanged(answer: str) -> None:
    provider, sent = _anthropic(_load(), _answer(_use("c1", TOOL)), _answer(_text()))
    ran, _ = await _run(provider, {TOOL: [answer]})
    assert ran == [TOOL]
    _assert_append_only(sent[1:])
    assert sorted(_deferred(sent[2])) == sorted(NOTION)


@pytest.mark.parametrize(
    ("answer", "cooldown"),
    [(FORBIDDEN, al._AUTH_FAILURE_COOLDOWN_ITERS), (THROTTLED, al._RATE_LIMIT_COOLDOWN_ITERS)],
)
async def test_the_prefix_is_unchanged_when_the_cooldown_ends(answer: str, cooldown: int) -> None:
    provider, sent = _anthropic(
        _load(), _answer(_use("c1", TOOL)), *_lookups(cooldown), _answer(_use("c2", TOOL)), _answer(_text())
    )
    ran, messages = await _run(provider, {TOOL: [answer]})
    assert ran == [TOOL, *["lookup"] * cooldown, TOOL]
    assert _refusals(messages) == []
    _assert_append_only(sent[1:])


async def test_a_tool_sent_up_front_stays_too() -> None:
    provider, sent = _anthropic(_answer(_use("c1", TOOL)), _answer(_use("c2", TOOL)), _answer(_text()))
    ran, messages = await _run(provider, {TOOL: [FORBIDDEN]}, gated=False)
    assert ran == [TOOL]
    assert len(_refusals(messages)) == 1
    _assert_append_only(sent)
    assert TOOL in [_name(t) for t in sent[-1]["tools"]]


async def test_a_call_to_a_cooling_tool_never_reaches_it_and_says_why() -> None:
    call = [_answer(_use(f"c{i}", TOOL)) for i in range(3)]
    provider, sent = _anthropic(_load(), *call, _answer(_text()))
    ran, messages = await _run(provider, {TOOL: [FORBIDDEN]})
    assert ran == [TOOL]
    first, second = _refusals(messages)
    assert "authentication or permission" in first
    # The refusals neither extend the cooldown nor count as failures of the tool.
    assert f"again in {al._AUTH_FAILURE_COOLDOWN_ITERS} step(s)" in first
    assert f"again in {al._AUTH_FAILURE_COOLDOWN_ITERS - 1} step(s)" in second
    assert not [m for m in messages if m.role == "system" and "tool failure" in (m.content or "")]
    _assert_append_only(sent[1:])


async def test_only_the_cooling_call_of_a_batch_is_refused() -> None:
    batch = _answer(_use("c2", TOOL), _use("c3", NOTION[4]))
    provider, _ = _anthropic(_load(), _answer(_use("c1", TOOL)), batch, _answer(_text()))
    ran, messages = await _run(provider, {TOOL: [THROTTLED]})
    assert ran == [TOOL, NOTION[4]]
    (refusal,) = _refusals(messages)
    assert "limiting the rate" in refusal


async def test_invalid_arguments_to_a_cooling_tool_are_not_a_failure() -> None:
    """The refusal comes before the validation, which counts toward the brake."""
    calls = [_answer(_use(f"c{i}", TOOL, unexpected=i)) for i in range(2, 5)]
    provider, _ = _anthropic(_load(), _answer(_use("c1", TOOL)), *calls, _answer(_text()))
    ran, messages = await _run(provider, {TOOL: [FORBIDDEN]})
    assert ran == [TOOL]
    assert len(_refusals(messages)) == 3


async def test_a_tool_called_in_spite_of_the_refusals_leaves_the_request() -> None:
    calls = [_answer(_use(f"c{i}", TOOL)) for i in range(1 + al._COOLING_REFUSED_TURNS_MAX)]
    provider, sent = _anthropic(_load(), *calls, _answer(_text()))
    ran, messages = await _run(provider, {TOOL: [FORBIDDEN]})
    assert ran == [TOOL]
    assert len(_refusals(messages)) == al._COOLING_REFUSED_TURNS_MAX
    assert TOOL in _deferred(sent[-2])
    assert TOOL not in [_name(t) for t in sent[-1]["tools"]]


async def test_the_trace_lists_only_what_can_be_called(monkeypatch: pytest.MonkeyPatch) -> None:
    listed: list[list[str]] = []

    def record(**kwargs: Any) -> Any:
        listed.append(kwargs["available_tools"])
        return langfuse_tracing.start_iteration_span(**kwargs)

    monkeypatch.setattr(al, "_lf_start_iter_span", record)
    provider, sent = _anthropic(_load(), _answer(_use("c1", TOOL)), _answer(_text()))
    await _run(provider, {TOOL: [FORBIDDEN]})
    assert TOOL in listed[1]
    assert TOOL not in listed[2]
    assert set(listed[2]) == {_name(t) for t in sent[2]["tools"]} - {TOOL}


async def test_loading_a_group_again_says_which_tool_is_cooling() -> None:
    provider, _ = _anthropic(_load(), _answer(_use("c1", TOOL)), _load(), _answer(_text()))
    _, messages = await _run(provider, {TOOL: [FORBIDDEN]})
    first, second = [m.content or "" for m in messages if m.name == LOAD_TOOLS_TOOL_NAME]
    assert "Not callable for now" not in first
    assert second.endswith(f"while it cools down: {TOOL}.")


async def test_a_provider_without_references_still_loses_the_tool() -> None:
    provider, sent = _anthropic(_load(), _answer(_use("c1", TOOL)), _answer(_text()))
    ran, messages = await _run(provider, {TOOL: [FORBIDDEN]}, model=OLDER)
    assert ran == [TOOL]
    assert _refusals(messages) == []
    assert TOOL in [_name(t) for t in sent[1]["tools"]]
    assert TOOL not in [_name(t) for t in sent[2]["tools"]]


async def test_the_gateway_keeps_the_prefix_too() -> None:
    def use(call_id: str, name: str, **arguments: Any) -> httpx.Response:
        call = {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
        return httpx.Response(
            200,
            json={
                "id": "1",
                "object": "chat.completion",
                "created": 1,
                "model": MODEL,
                "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    sent: list[dict[str, Any]] = []
    load = use("c0", LOAD_TOOLS_TOOL_NAME, groups=["integration:notion"])
    provider = _gateway(sent, load, use("c1", TOOL), use("c2", TOOL))
    ran, messages = await _run(provider, {TOOL: [FORBIDDEN]})
    assert ran == [TOOL]
    assert len(_refusals(messages)) == 1
    assert len(sent) == 4
    _assert_append_only(sent[1:])
    assert sorted(_deferred(sent[-1])) == sorted(NOTION)


async def test_which_providers_take_references() -> None:
    provider, _ = _anthropic()
    assert await provider_takes_tool_references(provider, MODEL)
    assert not await provider_takes_tool_references(provider, OLDER)
    assert await provider_takes_tool_references(FailoverLLMProvider(provider, []), MODEL)
    assert not await provider_takes_tool_references(SimpleNamespace(), MODEL)
    assert await provider_takes_tool_references(_gateway([]), MODEL)
    assert not await provider_takes_tool_references(_gateway([], marked=False), MODEL)
    tool_references.remember_refusal("anthropic", MODEL, "tool_reference is not supported")
    assert not await provider_takes_tool_references(provider, MODEL)
