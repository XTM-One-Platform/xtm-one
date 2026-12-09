"""A long web chat turn hands the rest of its task to its agent's work-item inbox (#4520)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.services import chat_turn_handoff as handoff
from app.tools import agent_loop as al
from app.tools.base import CallableToolExecutor, CompositeToolExecutor, ToolCall, ToolDefinition

AGENT = str(uuid.uuid4())
PERSON = str(uuid.uuid4())
CONV = str(uuid.uuid4())


def _inbox(**fields):
    base = {
        "owner_agent_id": AGENT,
        "user_id": PERSON,
        "correlation_prefix": "dev:",
        "priority_min": None,
        "writer": SimpleNamespace(may_write=True),
    }
    return SimpleNamespace(**{**base, **fields})


def _route(inboxes):
    return handoff.route_for(
        inboxes,
        agent_id=AGENT,
        user_id=PERSON,
        is_company_managed=False,
        conversation_id=CONV,
        user_message="open the pull request",
    )


def test_the_item_goes_to_the_agents_own_inbox_under_its_prefix():
    route = _route([_inbox()])
    assert route is not None
    assert route.correlation_key.startswith("dev:chat-handoff-")
    assert handoff.is_handoff_key(route.correlation_key)
    assert route.priority == "high"


def test_a_priority_floor_above_high_gets_an_urgent_item():
    assert _route([_inbox(priority_min="urgent")]).priority == "urgent"


@pytest.mark.parametrize(
    "inbox",
    [
        _inbox(owner_agent_id=str(uuid.uuid4())),
        _inbox(user_id=str(uuid.uuid4())),
    ],
    ids=["another-agent", "another-person"],
)
def test_no_inbox_of_the_agent_for_this_person_keeps_the_turn_in_chat(inbox):
    assert _route([inbox]) is None
    assert _route([]) is None


def test_the_agent_config_overrides_the_platform_thresholds(monkeypatch):
    monkeypatch.setattr(settings, "chat_turn_handoff_tool_calls", 40)
    monkeypatch.setattr(settings, "chat_turn_handoff_minutes", 15)
    assert handoff.thresholds_for({}) == handoff.Thresholds(40, 15)
    assert handoff.thresholds_for({"chat_handoff": {"tool_calls": 10}}) == handoff.Thresholds(10, 15)
    off = handoff.thresholds_for({"chat_handoff": {"tool_calls": 0, "minutes": 0}})
    assert not off.on


def _handoff_with(tool_calls: int, minutes: int = 0) -> handoff.ChatTurnHandoff:
    return handoff.ChatTurnHandoff(
        agent_id=AGENT,
        agent_name="Developer",
        is_company_managed=False,
        user_id=PERSON,
        conversation_id=CONV,
        user_message="open the pull request",
        route=handoff.InboxRoute("dev:chat-handoff-x", "high"),
        thresholds=handoff.Thresholds(tool_calls, minutes),
    )


def _round(n: int) -> list[ChatMessage]:
    out: list[ChatMessage] = []
    for i in range(n):
        out.append(
            ChatMessage(role="assistant", content="", tool_calls=[ToolCall(id=f"c{i}", name="read", arguments={})])
        )
        out.append(ChatMessage(role="tool", content=f"result {i}", tool_call_id=f"c{i}", name="read"))
    return out


def test_should_yield_at_the_tool_call_threshold():
    turn = _handoff_with(3)
    assert not turn.should_yield(_round(2))
    assert turn.should_yield(_round(3))
    assert turn.tool_calls_at_yield == 3


def test_the_item_carries_the_request_the_link_and_the_results():
    turn = _handoff_with(3)
    turn.should_yield(_round(3))
    text = turn.description(_round(3))
    assert "open the pull request" in text
    assert f"/chat?c={CONV}" in text
    assert "- read: result 2" in text
    assert "never run them again" in text


def test_the_reply_names_the_item_or_says_the_move_failed():
    item = {"id": str(uuid.uuid4()), "correlation_key": "dev:chat-handoff-x"}
    assert handoff.handoff_reply(item).startswith("Moved to background: [dev:chat-handoff-x](/tasks/work-items/")
    assert "failed" in handoff.handoff_reply(None)


def test_the_message_posted_back_is_the_result_or_says_cancelled():
    done = SimpleNamespace(status="done", correlation_key="k", result="The PR is merged.", id="i")
    assert handoff.result_message(done) == "The PR is merged."
    cancelled = SimpleNamespace(status="cancelled", correlation_key="k", result="", id="i")
    assert handoff.result_message(cancelled) == "The background work k was cancelled."


class _ScriptedLLM(BaseLLMProvider):
    provider_name = "stub"
    context_window = 100_000

    def __init__(self) -> None:
        self.call_count = 0

    async def chat(self, messages, model=None, tools=None, **kwargs):
        self.call_count += 1
        return ChatResponse(
            content="",
            model="stub",
            stop_reason="tool_calls",
            tool_calls=[ToolCall(id=f"c{self.call_count}", name="read", arguments={"page": self.call_count})],
        )

    async def chat_stream(self, messages, **kwargs):
        yield ""

    async def embed(self, text, model=None):
        return [0.0]

    async def list_models(self):
        return []


@pytest.fixture
def _quiet_langfuse(monkeypatch):
    monkeypatch.setattr(al, "_lf_start_llm_gen", lambda *a, **kw: None)
    monkeypatch.setattr(al, "_lf_end_generation", lambda *a, **kw: None)
    monkeypatch.setattr(al, "_lf_end_span", lambda *a, **kw: None)
    monkeypatch.setattr(al, "_lf_end_tool_span", lambda *a, **kw: None)
    monkeypatch.setattr(al, "_lf_start_iter_span", lambda **kw: None)
    monkeypatch.setattr(al, "_lf_start_tool_span", lambda **kw: None)


@pytest.mark.asyncio
async def test_the_loop_stops_at_a_boundary_with_every_call_answered(_quiet_langfuse):
    runs: list[int] = []
    executor = CallableToolExecutor()

    async def _read(page: int) -> str:
        runs.append(page)
        return f"page {page}"

    executor.register("read", _read)
    composite = CompositeToolExecutor()
    composite.add_tools(
        [
            ToolDefinition(
                name="read",
                description="Read",
                input_schema={"type": "object", "properties": {"page": {"type": "integer"}}},
                source="builtin:read",
            )
        ],
        executor,
    )
    llm = _ScriptedLLM()
    messages: list[ChatMessage] = [ChatMessage(role="user", content="go")]

    response = await al.run_agent_loop(
        llm=llm,
        messages=messages,
        tools=composite.all_tools,
        executor=composite,
        max_iterations=20,
        progressive_tools=False,
        should_yield=lambda work: handoff.count_tool_calls(work) >= 3,
    )

    assert response.stop_reason == al.HANDED_OFF_STOP_REASON
    assert response.content == ""
    assert runs == [1, 2, 3]
    assert llm.call_count == 3
    answered = {m.tool_call_id for m in messages if m.role == "tool"}
    asked = {c.id for m in messages if m.role == "assistant" for c in m.tool_calls or ()}
    assert asked == answered
