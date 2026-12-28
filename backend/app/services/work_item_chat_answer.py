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

"""A decision answered in a chat with the item's owning agent (#4519).

The person a ``needs_human`` work item waits for may answer it in a
conversation with the agent that owns the item ("go for B") instead of on its
card. The owning agent records that answer with ``record_decision_answer``
(``builtin_tools/decision_chat_answer.py``); this module holds the rules:

- the answering person is the authenticated user of the turn, read from the
  session, never from the message text;
- only the item's owning agent records it, and only in a conversation of that
  person (a consult, a relayed answer or an evaluation has no such
  conversation and the tool is not offered there);
- that person is the item's recipient (``recipient_clause``: the stored
  recipient, a member of its groups, else its user);
- the quote is the person's own words: it must appear in one of their recent
  messages of the conversation, so the stored answer is verbatim.

The answer then goes through ``work_item.answer_work_item`` exactly as a card
answer does (``payload.answer``, the stamped note, ``needs_human`` cleared, the
item back to its owner's inbox, the decisions row answered), under the surface
``chat`` with the conversation link, and one audit row names the agent and the
conversation.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import and_, select

from app.core.utils import safe_uuid

logger = logging.getLogger(__name__)

#: The decisions surface a chat answer is recorded under (``decision_router.SURFACES``).
CHAT_SURFACE = "chat"
#: The audit action of a chat answer.
AUDIT_ACTION = "answer_in_chat"
#: How many of the person's latest messages of the conversation a quote is looked up in.
QUOTE_MESSAGES = 20
#: The shortest prefix of an item id the tool takes.
MIN_ID_PREFIX = 8


class ChatAnswerRefusedError(ValueError):
    """The answer cannot be recorded from this conversation; nothing was written."""


def _words(text: str | None) -> str:
    return " ".join((text or "").split())


def quote_in_messages(quote: str, messages: list[str]) -> bool:
    """Whether *quote* is, whitespace aside, part of one of *messages*. Pure."""
    wanted = _words(quote).casefold()
    if not wanted:
        return False
    return any(wanted in _words(message).casefold() for message in messages)


async def waiting_item_ids(db: Any, *, agent_id: Any, user_id: Any) -> list[uuid.UUID]:
    """The ``needs_human`` items *agent_id* owns that wait for *user_id*, newest first."""
    from app.models.work_item import WorkItem
    from app.services.work_item_recipient import recipient_clause

    aid, uid = safe_uuid(str(agent_id)), safe_uuid(str(user_id))
    if aid is None or uid is None:
        return []
    rows = await db.execute(
        select(WorkItem.id)
        .where(
            and_(
                WorkItem.owner_agent_id == aid,
                WorkItem.needs_human.is_(True),
                WorkItem.status.notin_(("done", "cancelled")),
                recipient_clause(uid),
            )
        )
        .order_by(WorkItem.created_at.desc())
        .limit(50)
    )
    return list(rows.scalars().all())


async def _recent_user_messages(db: Any, conversation_id: uuid.UUID) -> list[str]:
    from app.models.chat import Message

    rows = await db.execute(
        select(Message.content)
        .where(Message.conversation_id == conversation_id, Message.role == "user")
        .order_by(Message.sequence.desc(), Message.created_at.desc())
        .limit(QUOTE_MESSAGES)
    )
    return [str(content or "") for content in rows.scalars().all()]


async def _card_revision_answered(db: Any, item_id: uuid.UUID, conversation_id: uuid.UUID, quote: str) -> int:
    """The revision of the item's card, for an answer the person wrote once they could read it (#7131).

    A card the platform widened (a re-test joined a launch approval) is not answered by words the person
    wrote before: they did not know what was added.
    """
    from app.models.chat import Message
    from app.models.decision import Decision, DecisionEvent
    from app.models.work_item import WorkItem
    from app.services.decision_ask import card_revision

    revision = card_revision(await db.scalar(select(WorkItem.ask).where(WorkItem.id == item_id)))
    if not revision:
        return 0
    widened_at = await db.scalar(
        select(DecisionEvent.created_at)
        .join(Decision, Decision.id == DecisionEvent.decision_id)
        .where(
            Decision.source_type == "work_item",
            Decision.source_id == item_id,
            Decision.status == "open",
            DecisionEvent.event == "asked",
        )
        .order_by(DecisionEvent.created_at.desc())
        .limit(1)
    )
    if widened_at is None:
        return revision
    since = await db.execute(
        select(Message.content)
        .where(
            Message.conversation_id == conversation_id, Message.role == "user", Message.created_at >= widened_at
        )
        .order_by(Message.sequence.desc())
        .limit(QUOTE_MESSAGES)
    )
    if not quote_in_messages(quote, [str(content or "") for content in since.scalars().all()]):
        raise ChatAnswerRefusedError(
            "more was added to this decision after the person wrote that: tell them what it covers now, "
            "and record what they answer"
        )
    return revision


def _pick(item_ids: list[uuid.UUID], raw: str) -> uuid.UUID:
    value = (raw or "").strip().lower()
    full = safe_uuid(value)
    if full is not None:
        if full in item_ids:
            return full
    elif len(value) >= MIN_ID_PREFIX:
        matches = [i for i in item_ids if str(i).startswith(value)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ChatAnswerRefusedError(f"'{raw}' names several waiting items: give the whole id")
    raise ChatAnswerRefusedError(
        "this item is not a decision of yours that waits for the person you are talking with: only the item's "
        "owning agent records an answer, and only its recipient gives it"
    )


async def answer_in_conversation(
    *,
    work_item_id: str,
    agent_id: str,
    user_id: str,
    conversation_id: str,
    quote: str,
    option: str | None = None,
) -> dict[str, Any]:
    """Record *quote* (and *option*) as the answer of *work_item_id*, given in *conversation_id*.

    *agent_id*, *user_id* and *conversation_id* come from the turn the tool
    runs in, never from the model. Raises :class:`ChatAnswerRefusedError` when
    a rule refuses it, and passes on the refusals of ``answer_work_item``
    (``WorkItemNotWaitingError``, ``ValueError`` for an unknown option).
    Returns the item as its owner reads it back.
    """
    from app.core.database import async_session
    from app.models.agent import Agent
    from app.models.chat import Conversation
    from app.models.decision_hooks import answer_surface
    from app.models.user import User
    from app.services import work_item as work_item_service
    from app.services.audit import log_audit
    from app.services.channel_continuation import conversation_link
    from app.services.company_managed_writes import person_writer

    words = (quote or "").strip()
    if not words:
        raise ChatAnswerRefusedError("quote the person's answer, in their own words")
    uid, cid, aid = safe_uuid(str(user_id)), safe_uuid(str(conversation_id)), safe_uuid(str(agent_id))
    if uid is None or cid is None or aid is None:
        raise ChatAnswerRefusedError("only a person's own conversation with the agent can carry an answer")
    async with async_session() as db:
        conversation = await db.get(Conversation, cid)
        if conversation is None or conversation.user_id != uid:
            raise ChatAnswerRefusedError("only a person's own conversation with the agent can carry an answer")
        person = await db.get(User, uid)
        if person is None or not getattr(person, "is_active", True):
            raise ChatAnswerRefusedError("the person of this conversation is not an active user")
        wid = _pick(await waiting_item_ids(db, agent_id=aid, user_id=uid), work_item_id)
        if not quote_in_messages(words, await _recent_user_messages(db, cid)):
            raise ChatAnswerRefusedError(
                "the quote is not in the person's messages of this conversation: record their own words, verbatim"
            )
        revision = await _card_revision_answered(db, wid, cid, words)
        agent = await db.get(Agent, aid)
        agent_name = getattr(agent, "name", None) or str(aid)
        person_name = getattr(person, "full_name", None) or person.email
        is_admin = bool(getattr(person, "is_admin", False))
    link = conversation_link(cid)
    token = answer_surface.set(CHAT_SURFACE)
    try:
        item = await work_item_service.answer_work_item(
            str(wid),
            user_id=str(uid),
            option=(option or "").strip() or None,
            text=words,
            answered_by=person_name,
            writer=person_writer(is_admin=is_admin, user_id=uid),
            in_conversation={"conversation_id": str(cid), "conversation_link": link, "agent": agent_name},
            ask_revision=revision,
        )
    finally:
        answer_surface.reset(token)
    if item is None:
        raise ChatAnswerRefusedError("the item is not readable by the person of this conversation")
    # The answer is stored by now: the audit row is best-effort, so a failure
    # writing it never reports a recorded answer as not recorded.
    try:
        async with async_session() as db:
            person = await db.get(User, uid)
            if person is not None:
                await log_audit(
                    db,
                    user=person,
                    action=AUDIT_ACTION,
                    entity_type="work_item",
                    entity_id=wid,
                    entity_name=str(item.get("title") or "")[:255],
                    summary=f"Answered work item {item.get('title')} in a chat with agent {agent_name}: {words}"[:1000],
                    details={
                        "agent_id": str(aid),
                        "conversation_id": str(cid),
                        "conversation_link": link,
                        "option": (option or "").strip() or None,
                        "surface": CHAT_SURFACE,
                    },
                )
                await db.commit()
    except Exception:
        logger.exception("audit row %s of work item %s not written; the answer is recorded", AUDIT_ACTION, wid)
    return item


__all__ = [
    "AUDIT_ACTION",
    "CHAT_SURFACE",
    "ChatAnswerRefusedError",
    "answer_in_conversation",
    "quote_in_messages",
    "waiting_item_ids",
]
