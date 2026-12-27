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

"""``record_decision_answer``: the owning agent records a decision its recipient answered in chat (#4519).

Offered only in a person's own conversation with an agent that owns at least
one ``needs_human`` item waiting for that person (``offers_chat_answer``), so
no other turn carries its schema. The person, the agent and the conversation
are bound when the tool is built, from the turn itself; the model passes the
item, the option and the person's words. The rules and the write are
``services/work_item_chat_answer.py``.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.utils import format_exception_message
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

logger = logging.getLogger(__name__)

CHAT_ANSWER_TOOL = "record_decision_answer"
_SOURCE = "builtin:coordination"


def build_decision_chat_answer_tools(
    *, agent_id: str, user_id: str, conversation_id: str
) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The chat answer tool of *agent_id* in *user_id*'s conversation *conversation_id*."""

    async def _record(work_item_id: str, quote: str, option: str = "") -> str:
        from app.services import work_item as work_item_service
        from app.services import work_item_chat_answer as chat_answer
        from app.services.channel_notices import notice
        from app.services.decision_cards import held_answer_key

        try:
            item = await chat_answer.answer_in_conversation(
                work_item_id=work_item_id,
                agent_id=agent_id,
                user_id=user_id,
                conversation_id=conversation_id,
                quote=quote,
                option=option or None,
            )
        except (chat_answer.ChatAnswerRefusedError, work_item_service.WorkItemNotWaitingError, ValueError) as exc:
            return f"Error: {exc}. Nothing was answered."
        except Exception as exc:
            logger.error("record_decision_answer failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the answer could not be recorded. Nothing was answered."
        if held := held_answer_key(item):
            # Recorded, held (#6580): never told as applied or handed back.
            return (
                f"Recorded the answer on work item `{item.get('id')}`, NOT applied; the item still waits. "
                f"Tell the person: {notice(held, 'en')} Do not answer it again in this turn."
            )
        return (
            f"Answered work item `{item.get('id')}` from this conversation: status {item.get('status')}; "
            "the card reads answered in chat with the quote and its link, and the item is back in its "
            "owner's queue. Do not run its work in this turn."
        )

    executor = CallableToolExecutor()
    executor.register(CHAT_ANSWER_TOOL, _record)
    definitions = [
        ToolDefinition(
            name=CHAT_ANSWER_TOOL,
            effects=Effects.ASKS,
            description=(
                "Record the answer the person you are talking with just gave to a decision a work item you own "
                "waits for from them: the item id, their words verbatim as quote, the option key when they chose one."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "work_item_id": {"type": "string"},
                    "quote": {"type": "string"},
                    "option": {"type": "string"},
                },
                "required": ["work_item_id", "quote"],
            },
            source=_SOURCE,
            priority=0,
        )
    ]
    return definitions, executor


async def offers_chat_answer(agent_id: Any, user_id: Any) -> bool:
    """Whether *agent_id* owns a decision waiting for *user_id*: the tool is offered only then.

    Read on a session of its own, so a failed read never aborts the caller's transaction.
    """
    from app.core.database import async_session
    from app.services.work_item_chat_answer import waiting_item_ids

    try:
        async with async_session() as db:
            return bool(await waiting_item_ids(db, agent_id=agent_id, user_id=user_id))
    except Exception as exc:
        logger.warning("chat answer offer read failed: %s", format_exception_message(exc))
        return False


__all__ = ["CHAT_ANSWER_TOOL", "build_decision_chat_answer_tools", "offers_chat_answer"]
