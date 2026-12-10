"""Unit rules of a decision answered in chat (#4519): the quote check and the tool's refusals."""

from __future__ import annotations

from typing import Any

import pytest

from app.services import work_item_chat_answer as chat_answer
from app.services.builtin_tools import decision_chat_answer
from app.services.decision_router import SURFACES
from app.tools.base import ToolCall


def test_the_chat_surface_is_a_router_surface() -> None:
    assert chat_answer.CHAT_SURFACE in SURFACES


@pytest.mark.parametrize(
    ("quote", "found"),
    [
        ("go for B", True),
        ("GO   for b", True),
        ("do 1 and 3, not 2", True),
        ("go for C", False),
        ("   ", False),
    ],
)
def test_a_quote_is_the_persons_own_words(quote: str, found: bool) -> None:
    messages = ["Thanks. OK, go for B.", "and do 1 and 3, not 2"]
    assert chat_answer.quote_in_messages(quote, messages) is found


def test_the_tool_takes_the_item_the_quote_and_an_option_only() -> None:
    definitions, _ = decision_chat_answer.build_decision_chat_answer_tools(
        agent_id="a", user_id="u", conversation_id="c"
    )
    [definition] = definitions
    assert definition.name == decision_chat_answer.CHAT_ANSWER_TOOL
    assert set(definition.input_schema["properties"]) == {"work_item_id", "quote", "option"}


@pytest.mark.asyncio
async def test_a_refusal_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refuse(**_k: Any) -> dict[str, Any]:
        raise chat_answer.ChatAnswerRefusedError("only its recipient gives it")

    monkeypatch.setattr(chat_answer, "answer_in_conversation", _refuse)
    _defs, executor = decision_chat_answer.build_decision_chat_answer_tools(
        agent_id="a", user_id="u", conversation_id="c"
    )
    out = await executor.execute_tool(
        ToolCall(id="1", name=decision_chat_answer.CHAT_ANSWER_TOOL, arguments={"work_item_id": "x", "quote": "go"})
    )
    assert "Nothing was answered" in str(out.content)
    assert "only its recipient" in str(out.content)


def test_an_unknown_item_is_refused_without_naming_others() -> None:
    import uuid

    waiting = [uuid.uuid4()]
    with pytest.raises(chat_answer.ChatAnswerRefusedError, match="owning agent"):
        chat_answer._pick(waiting, str(uuid.uuid4()))
    assert chat_answer._pick(waiting, str(waiting[0])[:8]) == waiting[0]
