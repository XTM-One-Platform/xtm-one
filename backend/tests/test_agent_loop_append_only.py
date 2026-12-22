"""The loop rewrites already-sent history only in batches, and never the catalogue (#6521)."""

from __future__ import annotations

import pytest

from app.llm.base import ChatMessage, ChatResponse, FileRef
from app.tools import agent_loop as al
from app.tools.base import ToolCall
from tests.test_progressive_tool_disclosure import (
    _executor_with_n_notion,
    _load,
    _quiet_langfuse,  # noqa: F401
)
from tests.test_progressive_tool_disclosure import _ScriptedLLM as _CatalogueLLM

_BUDGET = 48_000
_FILES_BUDGET = 2 * 1024 * 1024


def _transcript(*sizes: int) -> list[ChatMessage]:
    messages = [ChatMessage(role="user", content="q")]
    for i, size in enumerate(sizes):
        call = ToolCall(id=f"c{i}", name="get_page", arguments={"q": i})
        messages.append(ChatMessage(role="assistant", content="", tool_calls=[call]))
        messages.append(ChatMessage(role="tool", content=str(i) * size, tool_call_id=f"c{i}", name="get_page"))
    return messages


def _curate(messages: list[ChatMessage], **kwargs) -> None:
    never = lambda m: False  # noqa: E731
    al._curate_tool_results(
        messages,
        live_budget_chars=_BUDGET,
        files_budget_bytes=_FILES_BUDGET,
        is_unseen=never,
        is_protected=never,
        **kwargs,
    )


def _bodies(messages: list[ChatMessage]) -> list[str]:
    return [m.content for m in messages if m.role == "tool"]


def test_a_small_overflow_leaves_the_history_as_it_was_sent():
    messages = _transcript(8_000, 45_000)
    sent = _bodies(messages)
    _curate(messages)
    assert _bodies(messages) == sent


def test_the_overflow_is_cleared_in_one_batch_once_it_is_worth_it():
    messages = _transcript(8_000, 8_000, 45_000)
    _curate(messages)
    assert [al._is_curation_stub(b) for b in _bodies(messages)] == [True, True, False]


def test_a_transcript_up_for_compaction_is_curated_whatever_it_frees():
    messages = _transcript(8_000, 45_000)
    _curate(messages, flush=True)
    assert al._is_curation_stub(_bodies(messages)[0])


@pytest.mark.parametrize(("results", "stripped"), [(5, 0), (6, 4)])
def test_small_images_past_the_window_are_dropped_in_one_batch(results, stripped):
    messages = _transcript(*[10] * results)
    tools = [m for m in messages if m.role == "tool"]
    for i, m in enumerate(tools):
        m.files = [FileRef.from_bytes(b"png", f"{i}.png", "image/png", file_id=f"f{i}")]
    _curate(messages)
    assert sum(1 for m in tools if not m.files) == stripped


@pytest.mark.asyncio
async def test_a_re_cap_appends_the_new_catalogue_and_keeps_the_sent_one(_quiet_langfuse):  # noqa: F811
    class _DecliningLLM(_CatalogueLLM):
        cap = 64

        def __init__(self, script):
            super().__init__(script)
            self.system: list[list[str]] = []

        async def max_tools_for(self, model):
            return self.cap

        async def chat(self, messages, model=None, tools=None, **kwargs):
            self.system.append([m.content for m in messages if m.role == "system"])
            response = await super().chat(messages, model=model, tools=tools, **kwargs)
            if self._idx == 2:
                self.cap = 20
            return response

    composite, _ = _executor_with_n_notion(30)
    llm = _DecliningLLM(
        [
            _load("c1", groups=["integration:notion"]),
            ChatResponse(
                content="",
                model="stub",
                stop_reason="tool_calls",
                tool_calls=[ToolCall(id="c2", name="notion_tool_0", arguments={})],
            ),
            ChatResponse(content="done", model="stub"),
        ]
    )
    await al.run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="use notion")],
        tools=composite.all_tools,
        executor=composite,
        model="claude",
        max_iterations=5,
        progressive_tools=True,
    )

    first, last = llm.system[0], llm.system[-1]
    assert last[: len(first)] == first, "what was sent is never rewritten"
    assert any("accepts at most 20 tool schemas per request" in s for s in last[len(first) :])
