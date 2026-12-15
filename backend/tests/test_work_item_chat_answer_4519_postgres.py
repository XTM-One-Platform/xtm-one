"""A decision answered in a chat with the item's owning agent (#4519).

The recipient answers in their own conversation with the agent that owns the
item; the agent records it with ``record_decision_answer`` and the item is
answered exactly as from its card. Another person, another agent, a quote the
person never wrote, or a conversation that is not the person's are refused.
"""

from __future__ import annotations

import uuid
from typing import Any

import app.services.work_item as wi_service
import pytest
from app.models import decision_hooks
from app.models.audit_log import AuditLog
from app.models.chat import Conversation, Message
from app.models.decision import Decision
from app.services import work_item_chat_answer as chat_answer
from app.services.builtin_tools import decision_chat_answer
from app.tools.base import ToolCall
from sqlalchemy import select
from tests.test_work_item_decision_finish_1719_postgres import _asked
from tests.test_work_item_workspace_scope_postgres import (_make_agent,
                                                           _make_user,
                                                           _pointed_at_db,
                                                           _temp_database)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_table_cache() -> Any:
    decision_hooks._HAS_TABLE.clear()
    yield
    decision_hooks._HAS_TABLE.clear()


async def _conversation(session: Any, user: Any, agent: Any, said: str) -> Conversation:
    conversation = Conversation(id=uuid.uuid4(), user_id=user.id, agent_id=agent.id, channel="web")
    session.add(conversation)
    await session.flush()
    session.add(Message(conversation_id=conversation.id, role="user", content=said, sequence=1))
    await session.flush()
    return conversation


@pytest.mark.asyncio
async def test_the_recipient_answers_in_chat_and_the_item_goes_back_to_its_owner() -> None:
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="recipient@example.com")
            agent = await _make_agent(session)
            item = _asked(person, agent, "ship it?")
            session.add(item)
            conversation = await _conversation(session, person, agent, "OK, go for ship, today")
            await session.commit()
            item_id, cid = str(item.id), str(conversation.id)

        async with _pointed_at_db(sessions):
            assert await decision_chat_answer.offers_chat_answer(agent.id, person.id) is True
            _defs, executor = decision_chat_answer.build_decision_chat_answer_tools(
                agent_id=str(agent.id), user_id=str(person.id), conversation_id=cid
            )
            out = await executor.execute_tool(
                ToolCall(
                    id="1",
                    name=decision_chat_answer.CHAT_ANSWER_TOOL,
                    arguments={"work_item_id": item_id[:8], "option": "ship", "quote": "go for ship, today"},
                )
            )
            assert "Answered work item" in str(out.content), out.content
            view = await wi_service.get_work_item(item_id, user_id=str(person.id))

        async with sessions() as session:
            [row] = (
                (await session.execute(select(Decision).where(Decision.source_id == uuid.UUID(item_id))))
                .scalars()
                .all()
            )
            audits = (
                (await session.execute(select(AuditLog).where(AuditLog.action == chat_answer.AUDIT_ACTION)))
                .scalars()
                .all()
            )

    assert view is not None
    assert view["status"] == "open" and view["needs_human"] is False
    answer = view["payload"]["answer"]
    assert answer["option"] == "ship" and answer["text"] == "go for ship, today"
    assert answer["via"] == "chat" and answer["conversation_id"] == cid
    assert cid in answer["conversation_link"]
    assert answer["answered_by"] == "recipient"
    assert view["description"].split("\n", 1)[0].count("ANSWERED in chat by recipient")
    assert row.status == "answered" and row.surface == "chat" and row.answered_by == person.id
    assert len(audits) == 1 and audits[0].details["conversation_id"] == cid


@pytest.mark.asyncio
async def test_an_audit_failure_still_reports_the_recorded_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _broken_audit(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr("app.services.audit.log_audit", _broken_audit)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="audit@example.com")
            agent = await _make_agent(session)
            item = _asked(person, agent, "ship it?")
            session.add(item)
            conversation = await _conversation(session, person, agent, "go for ship")
            await session.commit()
            item_id, cid = str(item.id), str(conversation.id)

        async with _pointed_at_db(sessions):
            answered = await chat_answer.answer_in_conversation(
                work_item_id=item_id,
                agent_id=str(agent.id),
                user_id=str(person.id),
                conversation_id=cid,
                quote="go for ship",
                option="ship",
            )
            view = await wi_service.get_work_item(item_id, user_id=str(person.id))

    assert answered is not None
    assert view is not None and view["needs_human"] is False and view["payload"]["answer"]["text"] == "go for ship"


@pytest.mark.asyncio
async def test_another_person_another_agent_or_an_invented_quote_is_refused() -> None:
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="a@example.com")
            other = await _make_user(session, email="b@example.com")
            agent = await _make_agent(session)
            stranger = await _make_agent(session, name="Other agent")
            item = _asked(person, agent, "ship it?")
            session.add(item)
            mine = await _conversation(session, person, agent, "go for ship")
            theirs = await _conversation(session, other, agent, "go for ship")
            elsewhere = await _conversation(session, person, stranger, "go for ship")
            await session.commit()
            item_id = str(item.id)

        async with _pointed_at_db(sessions):
            # User B, in their own chat with the owning agent: not the recipient.
            assert await decision_chat_answer.offers_chat_answer(agent.id, other.id) is False
            with pytest.raises(chat_answer.ChatAnswerRefusedError):
                await chat_answer.answer_in_conversation(
                    work_item_id=item_id,
                    agent_id=str(agent.id),
                    user_id=str(other.id),
                    conversation_id=str(theirs.id),
                    quote="go for ship",
                    option="ship",
                )
            # User A, in a chat with another agent: not the owning agent.
            with pytest.raises(chat_answer.ChatAnswerRefusedError):
                await chat_answer.answer_in_conversation(
                    work_item_id=item_id,
                    agent_id=str(stranger.id),
                    user_id=str(person.id),
                    conversation_id=str(elsewhere.id),
                    quote="go for ship",
                    option="ship",
                )
            # A conversation that is not the person's (a relayed answer).
            with pytest.raises(chat_answer.ChatAnswerRefusedError):
                await chat_answer.answer_in_conversation(
                    work_item_id=item_id,
                    agent_id=str(agent.id),
                    user_id=str(person.id),
                    conversation_id=str(theirs.id),
                    quote="go for ship",
                    option="ship",
                )
            # Words the person never wrote in this conversation.
            with pytest.raises(chat_answer.ChatAnswerRefusedError, match="verbatim"):
                await chat_answer.answer_in_conversation(
                    work_item_id=item_id,
                    agent_id=str(agent.id),
                    user_id=str(person.id),
                    conversation_id=str(mine.id),
                    quote="ship and also delete the branch",
                    option="ship",
                )
            view = await wi_service.get_work_item(item_id, user_id=str(person.id))

    assert view is not None and view["needs_human"] is True and view["status"] == "blocked"
    assert "answer" not in (view.get("payload") or {})
