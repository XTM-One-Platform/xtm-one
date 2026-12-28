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

"""A tool result removed from the context is not a result never read (#7074).

Agents wrote a correct value from a large result, lost sight of the result to
the curation or to a compaction, then recorded that the value had never been
read. What replaces a removed result now says its absence proves nothing, a
cleared WRITE never invites a second write, and the summariser of a compaction
sees what the agent wrote through a tool.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core import redaction
from app.llm.base import ChatMessage, ChatResponse
from app.tools import agent_loop as al
from app.tools.agent_loop import _LoopBreaker
from app.tools.base import CallableToolExecutor, CompositeToolExecutor, ToolCall, ToolDefinition
from app.tools.effects import Effects
from tests.test_semantic_compaction import _StubSummarizerLLM
from tests.test_tool_call_dedup import (
    _quiet_langfuse,  # noqa: F401 - pytest fixture
    _ScriptedLLM,
    _tool_call_response,
    _tool_messages,
)

_CAP = al._SEMANTIC_COMPACTION_TRANSCRIPT_MSG_CHARS


def _turn(call_id: str, name: str, arguments: dict[str, object], body: str) -> list[ChatMessage]:
    return [
        ChatMessage(role="assistant", content="", tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)]),
        ChatMessage(role="tool", content=body, tool_call_id=call_id, name=name),
    ]


def _is_write(name: str, _arguments: object) -> bool:
    return name.startswith(("merge_", "add_"))


def _cleared(name: str, **kwargs: Any) -> str:
    """The stub the real clearing leaves of an old large result of the tool *name*."""
    messages = [ChatMessage(role="user", content="go")]
    messages += _turn("a", name, {"key": "K-1"}, "kind:asset/web-1 at 192.0.2.10 " + "x" * 20_000)
    messages += _turn("b", "get_page", {}, "y" * 5_000)
    al._clear_stale_tool_results(messages, live_budget_chars=1_000, **kwargs)
    return messages[2].content


# ── The stubs ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("cached", [False, True])
def test_both_stubs_of_a_read_carry_the_rule_and_still_match(cached: bool) -> None:
    stub = _cleared("get_asset", is_cached_call=lambda _name, _args: cached, is_write_call=_is_write)
    assert ("ONE re-call" in stub) is cached
    assert al._REMOVED_RESULT_RULE in stub
    assert "Re-call the tool before stating anything about it." in stub
    assert al._is_curation_stub(stub)
    assert al._is_refetchable_stub(stub)


def test_the_rule_never_says_that_what_was_written_is_right() -> None:
    rule = al._REMOVED_RESULT_RULE
    assert "no evidence a value is wrong or was never read" in rule
    assert "Withdraw or correct it only if a new read differs." in rule
    assert "stands" not in rule


def test_a_cleared_write_never_invites_a_second_write() -> None:
    stub = _cleared("merge_cases", is_cached_call=lambda _name, _args: True, is_write_call=_is_write)
    assert "for key=K-1 (20,0" in stub
    assert "The call already ran" in stub and "do NOT repeat it to see its result" in stub
    assert "with a read" in stub
    assert al._REMOVED_RESULT_RULE in stub
    assert "e-call" not in stub and "re-fetchable" not in stub
    assert al._is_curation_stub(stub)
    assert not al._is_refetchable_stub(stub)


def test_the_breaker_counts_the_repeat_of_a_cleared_write() -> None:
    def _asks(name: str) -> list[str]:
        transcript: list[ChatMessage] = []
        breaker = _LoopBreaker(
            identical_warn=2, identical_refuse=0, similar_warn=0, similar_refuse=0, transcript=transcript
        )
        args: dict[str, object] = {"key": "K-1"}
        actions = [breaker.screen(name, args).action]
        transcript += _turn("a", name, args, "x" * 20_000)
        breaker.record_answer(name, args, transcript[-1])
        transcript += _turn("b", "get_page", {}, "y" * 5_000)
        al._clear_stale_tool_results(transcript, live_budget_chars=1_000, is_write_call=_is_write)
        actions.append(breaker.screen(name, args).action)
        return actions

    assert _asks("get_case") == ["allow", "allow"], "the re-read the stub invited is forgiven"
    assert _asks("merge_cases") == ["allow", "warn"]


def test_a_pruned_result_says_it_too_and_the_prune_still_frees() -> None:
    messages = [ChatMessage(role="user", content="go")]
    for i in range(12):
        messages += _turn(f"c{i}", "get_page", {"page": i}, "z" * (5_000 if i % 2 else 250))
    before = al._transcript_chars(messages)
    al._prune_session_context(messages, max_session_chars=1)

    bodies = [m.content for m in messages if m.role == "tool"][: -al._RECENT_TOOL_RESULTS_KEEP]
    assert bodies and all(b.startswith("[Pruned tool result") and len(b) < 250 for b in bodies)
    assert all(al._REMOVED_IS_NOT_UNREAD in b for b in bodies[1::2])
    assert not any(al._REMOVED_IS_NOT_UNREAD in b for b in bodies[::2]), "a short body keeps the bare stub"
    assert not any("e-call" in b or "new read" in b for b in bodies), "the prune invites nothing"
    assert al._transcript_chars(messages) < before
    again = [m.content for m in messages]
    al._prune_session_context(messages, max_session_chars=1)
    assert [m.content for m in messages] == again, "a pruned stub is never pruned again"


def test_the_prune_takes_whole_bodies_before_the_stubs_of_the_curation() -> None:
    stub = _cleared("merge_cases", is_write_call=_is_write)
    messages = [ChatMessage(role="user", content="go")]
    messages += _turn("w", "merge_cases", {}, stub)
    for i in range(al._RECENT_TOOL_RESULTS_KEEP + 1):
        messages += _turn(f"c{i}", "get_page", {"page": i}, "z" * 5_000)
    total = al._transcript_chars(messages)

    al._prune_session_context(messages, max_session_chars=total - 1_000)
    assert messages[2].content == stub
    assert messages[4].content.startswith("[Pruned tool result")

    al._prune_session_context(messages, max_session_chars=1)
    assert messages[2].content.startswith("[Pruned tool result"), "it goes when the bodies are not enough"


# ── The compaction ───────────────────────────────────────────────────────────


async def _summary(middle: list[ChatMessage], llm: _StubSummarizerLLM | None = None) -> str:
    return await al._summarize_messages_for_context(
        llm or _StubSummarizerLLM("SUMMARY"), middle, model="stub", is_write_call=_is_write
    )


@pytest.mark.asyncio
async def test_a_cut_result_leaves_a_guard_that_covers_any_value() -> None:
    summary = await _summary(_turn("a", "get_asset", {"key": "K-1"}, "192.0.2.10 " + "x" * (3 * _CAP)))
    assert 're-run get_asset({"key": "K-1"}) to read the rest' in summary
    assert "never write a value they held from memory" in summary
    assert summary.endswith(al._REMOVED_RESULT_RULE)
    assert " id " not in summary


@pytest.mark.asyncio
async def test_a_whole_result_adds_nothing() -> None:
    assert await _summary(_turn("a", "get_asset", {}, "192.0.2.10")) == "SUMMARY"


@pytest.mark.asyncio
async def test_a_read_cleared_before_the_compaction_still_leaves_the_guard() -> None:
    stub = _cleared("get_asset")
    assert len(stub) < _CAP, "the premise: the stub itself is not cut, so it gives no hint"
    summary = await _summary(_turn("a", "get_asset", {}, stub))
    assert summary.startswith("SUMMARY") and summary.endswith(al._REMOVED_RESULT_RULE)


@pytest.mark.asyncio
async def test_the_hint_of_a_cut_write_never_says_to_run_it_again() -> None:
    llm = _StubSummarizerLLM("SUMMARY")
    summary = await _summary(_turn("a", "merge_cases", {"key": "K-1"}, "x" * (3 * _CAP)), llm)
    assert 'merge_cases({"key": "K-1"}) already ran' in summary
    assert "do NOT repeat it" in summary
    assert "re-run" not in summary
    assert llm.last_messages is not None
    assert "re-run" not in llm.last_messages[-1].content


@pytest.mark.asyncio
async def test_a_value_written_through_a_tool_reaches_the_summariser() -> None:
    llm = _StubSummarizerLLM("SUMMARY")
    max_tokens: list[int] = []
    chat = llm.chat

    async def _chat(messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        max_tokens.append(kwargs["max_tokens"])
        response: ChatResponse = await chat(messages, **kwargs)  # type: ignore[no-untyped-call]
        return response

    llm.chat = _chat  # type: ignore[method-assign]
    middle = _turn("a", "add_case_note", {"text": "Ticket ABC-123, host 192.0.2.10"}, "saved")
    middle += _turn("b", "search_assets", {"query": "only a read"}, "none")
    await _summary(middle, llm)

    assert llm.last_messages is not None
    transcript = llm.last_messages[-1].content
    assert "Arguments of the write call add_case_note: " in transcript
    assert "Ticket ABC-123, host 192.0.2.10" in transcript
    assert "only a read" not in transcript
    assert max_tokens == [al._SEMANTIC_COMPACTION_ID_TABLE_MAX_TOKENS], "the summary has the room to carry them"


def test_the_written_arguments_are_bounded_and_the_newest_are_kept() -> None:
    middle: list[ChatMessage] = []
    for i in range(40):
        middle += _turn(f"c{i}", "add_case_note", {"text": f"note-{i:02d} " + "n" * 10_000}, "saved")
    transcript, _hints, chars = al._inloop_transcript_parts(middle, _is_write)
    assert 0 < chars <= al._SEMANTIC_COMPACTION_WRITE_ARGS_TOTAL_CHARS
    assert "note-39" in transcript and "note-00" not in transcript
    assert len(transcript) < al._SEMANTIC_COMPACTION_WRITE_ARGS_TOTAL_CHARS + 40 * 200


def test_a_known_secret_never_reaches_the_summariser_through_the_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(al, "redact_known_secrets", lambda data: {**data, "token": "[masked]"})
    middle = _turn("a", "add_case_note", {"token": "hunter2-hunter2"}, "x" * (3 * _CAP))
    transcript, hints, _chars = al._inloop_transcript_parts(middle, _is_write)
    assert "hunter2" not in transcript + "".join(hints)
    assert "[masked]" in transcript
    assert redaction.redact_known_secrets({"a": "b"}) == {"a": "b"}, "outside a scope nothing is masked"


@pytest.mark.asyncio
async def test_two_compactions_in_a_row_keep_the_guard() -> None:
    messages = [ChatMessage(role="user", content="TASK")]
    for i in range(12):
        messages += _turn(f"a{i}", "get_asset", {"key": f"K-{i}", "pad": "p" * 250}, "x" * 5_000)
    llm = _StubSummarizerLLM("SUMMARY " + "s" * 3_000)
    assert await al._semantic_compact_session_context(llm, messages, model=None, is_write_call=_is_write)
    assert al._REMOVED_RESULT_RULE in messages[1].content

    # Nothing cut in the second middle but the first summary itself.
    messages += [ChatMessage(role="assistant", content=f"step {i} " + "t" * 1_400) for i in range(20)]
    messages = [m for m in messages if m.role != "tool" and not m.tool_calls]
    llm.summary = "SECOND"
    assert await al._semantic_compact_session_context(llm, messages, model=None, is_write_call=_is_write)
    summaries = [m.content for m in messages if al._SEMANTIC_COMPACTION_MARKER in (m.content or "")]
    assert len(summaries) == 1 and "SECOND" in summaries[0]
    assert summaries[0].endswith(al._REMOVED_RESULT_RULE)


# ── The loop hands the declared effects over ─────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.usefixtures("_quiet_langfuse")
async def test_the_loop_reads_the_declared_effects_and_the_call_itself() -> None:
    """The tool is a write by its declaration, whatever its name; the call it
    declares read-only for these arguments is a read."""
    executor = CallableToolExecutor()

    async def _handler(**kwargs: Any) -> str:
        return f"{kwargs['mode']} " + "x" * 30_000

    executor.register("get_records", _handler)
    composite = CompositeToolExecutor()
    composite.add_tools(
        [
            ToolDefinition(
                name="get_records",
                description="records",
                input_schema={"type": "object", "properties": {"mode": {"type": "string"}}},
                effects=Effects.CHANGES,
                read_only_call=lambda arguments: arguments.get("mode") == "preview",
            )
        ],
        executor,
    )

    def _call(call_id: str, mode: str) -> ToolCall:
        return ToolCall(id=call_id, name="get_records", arguments={"mode": mode})

    llm = _ScriptedLLM(
        [
            _tool_call_response(_call("w", "apply"), _call("r", "preview")),
            ChatResponse(
                content="From the records: " + "detail " * 200,
                model="stub",
                stop_reason="tool_calls",
                tool_calls=[_call("last", "other")],
            ),
            ChatResponse(content="Done.", model="stub"),
        ]
    )
    messages = [ChatMessage(role="user", content="apply")]
    await al.run_agent_loop(
        llm=llm,
        messages=messages,
        tools=composite.all_tools,
        executor=composite,
        max_iterations=5,
        progressive_tools=False,
    )
    written, read = (_tool_messages(messages, call_id)[0].content for call_id in ("w", "r"))
    assert "do NOT repeat it to see its result" in written and not al._is_refetchable_stub(written)
    assert al._is_refetchable_stub(read)
