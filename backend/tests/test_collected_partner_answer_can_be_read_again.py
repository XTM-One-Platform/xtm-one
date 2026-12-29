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

"""A partner answer cleared from the context can be collected again (#7237).

A run collected a partner's answer beside a large read. The large read took the
protection of the answer away, the answer was cleared, and the text left in its
place forbade the call that returns it: the agent gave the answer up.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.a2a.client.tool import build_delegation_tool
from app.core.config import settings
from app.llm.base import ChatMessage, ChatResponse
from app.tools import agent_loop as al
from app.tools.base import (
    CallableToolExecutor,
    CompositeToolExecutor,
    ToolCall,
    ToolDefinition,
    call_is_read_only,
    call_keeps_cached_reads,
)
from app.tools.effects import Effects
from tests.test_tool_call_dedup import (
    _quiet_langfuse,  # noqa: F401 - pytest fixture
    _ScriptedLLM,
    _tool_call_response,
    _tool_messages,
)

_COLLECT: dict[str, object] = {"continue_task_id": "task-1"}
_ANSWER = "deadline 2027-01-04 "
_ANSWER_CHARS = 4_873


def _partner() -> ToolDefinition:
    """The real definition an agent bound to a partner is offered."""
    integration = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001", name="Contoso", provider="oauth_a2a", user_id=None
    )
    target = SimpleNamespace(
        declared_name="Triage", declared_skills=["triage"], signature_state="unsigned", card_url="https://example.com"
    )
    return build_delegation_tool(integration, target)


def _tools() -> tuple[CompositeToolExecutor, list[tuple[str, dict[str, Any]]]]:
    """The partner, a page reader of the size asked, and an agent to consult."""
    executed: list[tuple[str, dict[str, Any]]] = []
    executor = CallableToolExecutor()
    partner = _partner()

    async def _delegate(message: str = "", continue_task_id: str | None = None) -> str:
        executed.append(("partner", {"message": message, "continue_task_id": continue_task_id}))
        # Numbered, so a second answer is never folded into the first as a duplicate.
        return (_ANSWER + f"read {len(executed)} ").ljust(_ANSWER_CHARS, "a")

    async def _page(size: int) -> str:
        executed.append(("page", {"size": size}))
        return "p" * size

    async def _consult(question: str) -> str:
        executed.append(("consult", {"question": question}))
        return "c" * _ANSWER_CHARS

    executor.register(partner.name, _delegate)
    executor.register("get_page", _page)
    executor.register("consult_agent", _consult)
    composite = CompositeToolExecutor()
    composite.add_tools(
        [
            partner,
            ToolDefinition(
                name="get_page",
                description="read a page",
                input_schema={"type": "object", "properties": {"size": {"type": "integer"}}},
            ),
            ToolDefinition(
                name="consult_agent",
                description="ask an agent",
                input_schema={"type": "object", "properties": {"question": {"type": "string"}}},
                effects=Effects.ASKS,
            ),
        ],
        executor,
    )
    return composite, executed


def _ask(call_id: str, arguments: dict[str, object]) -> ToolCall:
    return ToolCall(id=call_id, name=_partner().name, arguments=arguments)


def _page(call_id: str, size: int) -> ToolCall:
    return ToolCall(id=call_id, name="get_page", arguments={"size": size})


async def _run(script: list[ChatResponse], **kwargs: Any) -> tuple[list[ChatMessage], list[tuple[str, dict[str, Any]]]]:
    composite, executed = _tools()
    messages = [ChatMessage(role="user", content="answer the case")]
    await al.run_agent_loop(
        llm=_ScriptedLLM(script),
        messages=messages,
        tools=composite.all_tools,
        executor=composite,
        max_iterations=10,
        progressive_tools=False,
        **kwargs,
    )
    return messages, executed


def _written_then(*calls: ToolCall) -> ChatResponse:
    """A turn that writes about what was read, which ends its protection, and calls again."""
    return ChatResponse(
        content="From the records: " + "detail " * 200, model="stub", stop_reason="tool_calls", tool_calls=list(calls)
    )


_DONE = ChatResponse(content="Done.", model="stub")


# ── What the tool declares ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("arguments", "collects"),
    [
        (_COLLECT, True),
        ({"continue_task_id": "task-1", "message": ""}, True),
        ({"continue_task_id": "task-1", "message": " \n"}, True),
        ({"continue_task_id": "task-1", "message": None}, True),
        ({"continue_task_id": "task-1", "message": "the tenant is A"}, False),
        ({"message": "triage this"}, False),
        ({"continue_task_id": "", "message": ""}, False),
        ({}, False),
    ],
)
def test_only_a_collect_is_a_read_and_it_never_keeps_the_cached_reads(
    arguments: dict[str, object], collects: bool
) -> None:
    definition = _partner()
    assert call_is_read_only(definition, arguments) is collects
    assert not call_keeps_cached_reads(definition, arguments)


# ── The loop ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.usefixtures("_quiet_langfuse")
@pytest.mark.parametrize("partner_first", [True, False])
async def test_an_oversized_read_never_clears_the_partner_answer_beside_it(partner_first: bool) -> None:
    reads = [_page("large", 45_000), _page("medium", 14_491)]
    collect = _ask("partner", _COLLECT)
    messages, _executed = await _run(
        [
            _tool_call_response(*([collect, *reads] if partner_first else [*reads, collect])),
            _tool_call_response(_page("next", 17_300)),
            _DONE,
        ],
        working_window_tokens=60_000,
    )
    assert al._is_refetchable_stub(_tool_messages(messages, "large")[0].content), "the premise: the window is short"
    assert _ANSWER in _tool_messages(messages, "partner")[0].content


@pytest.mark.asyncio
@pytest.mark.usefixtures("_quiet_langfuse")
async def test_a_cleared_collect_invites_the_call_and_a_cleared_message_never_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_loop_identical_call_warn_after", 2)
    messages, executed = await _run(
        [
            _tool_call_response(
                _ask("collect", _COLLECT),
                _ask("work", {"message": "triage this"}),
                _ask("follow_up", {"message": "the tenant is A", "continue_task_id": "task-1"}),
                ToolCall(id="consult", name="consult_agent", arguments={"question": "who owns it?"}),
            ),
            _written_then(_page("large", 60_000)),
            _tool_call_response(_ask("again", _COLLECT)),
            _DONE,
        ]
    )
    cleared = _tool_messages(messages, "collect")[0].content
    assert al._is_refetchable_stub(cleared)
    assert "do NOT repeat it" not in cleared
    for call_id in ("work", "follow_up", "consult"):
        stub = _tool_messages(messages, call_id)[0].content
        assert "do NOT repeat it to see its result" in stub, call_id
        assert al._ASK_AGAIN_RULE in stub, call_id
        assert not al._is_refetchable_stub(stub), call_id

    assert _ANSWER in _tool_messages(messages, "again")[0].content
    assert [args for name, args in executed if name == "partner" and not args["message"]] == [
        {"message": "", "continue_task_id": "task-1"}
    ] * 2
    assert not any("repeated identical call" in (m.content or "") for m in messages if m.role == "system")


@pytest.mark.asyncio
@pytest.mark.usefixtures("_quiet_langfuse")
async def test_two_identical_collects_both_reach_the_partner_and_drop_the_cached_reads() -> None:
    messages, executed = await _run(
        [
            _tool_call_response(_page("p1", 100)),
            _tool_call_response(_page("p2", 100)),
            _tool_call_response(_ask("c1", _COLLECT)),
            _tool_call_response(_ask("c2", _COLLECT)),
            _tool_call_response(_page("p3", 100)),
            _DONE,
        ]
    )
    assert [name for name, _args in executed] == ["page", "partner", "partner", "page"], "p2 alone came from the cache"
    assert _tool_messages(messages, "p2")[0].content.startswith(al._DEDUP_CACHE_MARKER)


# ── The protection of a turn's unwritten results ─────────────────────────────


@pytest.mark.parametrize(
    ("sizes", "budget", "gate", "kept"),
    [
        ([1_000, 5_000, 1_000], 2_500, None, [0, 2]),
        ([1_000, 5_000, 1_000], 1_500, 2_000, [0, 2]),
        # Past the gate or the budget, the total stays bounded whatever is left.
        ([1_000, 5_000, 1_000], 1_500, 1_900, [2]),
        ([400, 1_000, 1_000, 1_000], 2_500, None, [0, 2, 3]),
    ],
)
def test_a_result_that_does_not_fit_leaves_the_older_ones_protected(
    sizes: list[int], budget: int, gate: int | None, kept: list[int]
) -> None:
    results = [
        ChatMessage(role="tool", content="x" * size, tool_call_id=f"c{i}", name="get_page")
        for i, size in enumerate(sizes)
    ]
    protected = al._unwritten_turn_results(
        [ChatMessage(role="user", content="q"), *results],
        is_history=lambda _message: False,
        budget_chars=budget,
        gate_chars=gate,
    )
    assert protected == {id(results[i]) for i in kept}
    assert sum(sizes[i] for i in kept) <= max(budget, gate or 0)
