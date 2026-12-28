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

"""A work item's notification sent through a Microsoft integration: a Teams chat, a Teams channel, an email.

The channels ``teams_dm``, ``teams_channel`` and ``email`` of ``channels/notify_channels``
send with the tools named here, as the item's agent may.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any

from app.core.utils import format_exception_message
from app.services.work_item_notify import (
    SELF_CHAT_ID,
    AgentCall,
    NotifyError,
    PermanentNotifyError,
    agent_tool_caller,
    send_failure,
)

logger = logging.getLogger(__name__)

INTEGRATION_MISSING = "payload.notify.integration must name the Microsoft integration that sends it"

#: The integration tool that opens a 1:1 chat and posts its first message.
_CHAT_TOOL = "create_microsoft_chat"
#: The integration tools that post in an existing chat and in a channel.
_CHAT_MESSAGE_TOOL = "send_microsoft_chat_message"
_CHANNEL_TOOL = "send_microsoft_channel_message"
_EMAIL_TOOL = "send_microsoft_email"
#: The sentence each tool answers on success; anything else is a failure.
_SENT: dict[str, str] = {
    _CHAT_TOOL: "Initial message sent.",
    _EMAIL_TOOL: "Email sent to ",
    _CHAT_MESSAGE_TOOL: "Chat message sent.",
    _CHANNEL_TOOL: "Message sent to channel.",
    "update_microsoft_chat_message": "Chat message updated.",
    "update_microsoft_channel_message": "Channel message updated.",
}
#: Graph's answer to a 1:1 chat whose recipient is the sending account itself.
_SELF_RECIPIENT = "duplicate chat members"


def agent_graph_caller(item: Any, integration_ref: str) -> AbstractAsyncContextManager[AgentCall]:
    """The Microsoft tool calls the item's agent may make through *integration_ref* (:func:`agent_tool_caller`)."""
    return agent_tool_caller(item, integration_ref, "microsoft", _SENT)


def _is_teams_id(value: str) -> bool:
    """A Teams id that stays one Graph URL path segment."""
    return (
        bool(value)
        and len(value) <= 512
        and value not in (".", "..")
        and not any(c in value for c in "/\\?#%")
        and not any(c.isspace() for c in value)
    )


def clean_channel(spec: Mapping[str, Any]) -> dict[str, str]:
    """A Teams channel: ``team_id`` and ``channel_id``."""
    team_id = str(spec.get("team_id") or "").strip()
    channel_id = str(spec.get("channel_id") or "").strip()
    if not (_is_teams_id(team_id) and _is_teams_id(channel_id)):
        raise NotifyError(
            "payload.notify with channel teams_channel needs team_id and channel_id "
            "(list_microsoft_teams_and_channels gives them)"
        )
    return {"channel": "teams_channel", "team_id": team_id, "channel_id": channel_id}


def clean_email(spec: Mapping[str, Any]) -> dict[str, str]:
    """An email: ``user``, one address."""
    user = str(spec.get("user") or "").strip()
    if "@" not in user or any(c.isspace() or c == "," for c in user):
        raise NotifyError("payload.notify with channel email needs user, one email address")
    return {"channel": "email", "user": user}


def clean_chat(spec: Mapping[str, Any]) -> dict[str, str]:
    """A Teams chat: ``user``, a person's email, or ``chat_id``, an existing chat."""
    user = str(spec.get("user") or "").strip()
    chat_id = str(spec.get("chat_id") or "").strip()
    if user and chat_id:
        raise NotifyError(
            "payload.notify names either user (a person's email) or chat_id (an existing Teams chat), not both"
        )
    if chat_id:
        if not _is_teams_id(chat_id):
            raise NotifyError(
                "payload.notify.chat_id is not a Teams chat id (list_microsoft_chats gives "
                f"them; {SELF_CHAT_ID} is the sending account's own chat)"
            )
        return {"channel": "teams_dm", "chat_id": chat_id}
    if "@" not in user:
        raise NotifyError(
            "payload.notify.user must be the recipient's email address; for a chat or a "
            "channel that is not a person, set chat_id, or channel teams_channel with "
            "team_id and channel_id"
        )
    return {"channel": "teams_dm", "user": user}


def names_a_channel(spec: Mapping[str, Any]) -> bool:
    """Whether an ask without a channel name carries the ids of a Teams channel."""
    return bool(spec.get("team_id") or spec.get("channel_id"))


def chat_label(spec: Mapping[str, Any]) -> str:
    if spec.get("chat_id"):
        return "the account's own Teams chat" if spec["chat_id"] == SELF_CHAT_ID else "a Teams chat"
    return str(spec.get("user") or "")


def recipient_key(spec: Mapping[str, Any]) -> str:
    """The chat, else the person, an ask sends to."""
    return str(spec.get("chat_id") or spec.get("user") or "")


def tool_call(spec: Mapping[str, Any], text: str, subject: str = "") -> tuple[str, dict[str, Any]]:
    """The integration tool and its arguments that deliver *text* to the ask's target.

    *subject* is the email's subject (channel ``email``); the Teams tools ignore it.
    """
    if spec.get("channel") == "email":
        return _EMAIL_TOOL, {
            "to": str(spec["user"]),
            "subject": (subject or "Work item notification")[:200],
            "body": text,
            "content_type": "text",
        }
    if spec.get("channel") == "teams_channel":
        return _CHANNEL_TOOL, {
            "team_id": str(spec["team_id"]),
            "channel_id": str(spec["channel_id"]),
            "message": text,
        }
    if spec.get("chat_id"):
        return _CHAT_MESSAGE_TOOL, {"chat_id": str(spec["chat_id"]), "message": text}
    return _CHAT_TOOL, {"members": str(spec["user"]), "message": text}


async def send(item: Any, spec: Mapping[str, Any], text: str) -> None:
    """Send *text* to the ask's target (a person, a chat or a channel), as the item's agent may.

    The send is a tool call of :func:`agent_graph_caller`. A ``user`` that is
    the sending account itself is refused by Graph ("Duplicate chat
    members"); the text then goes to the account's own chat (``48:notes``)
    through ``send_microsoft_chat_message``. A refusal no retry fixes raises
    :class:`PermanentNotifyError`.

    An item that waits for a decision goes as the bot's card first when the
    bot is in the target (#842 S9, :func:`_send_decision_card`).
    """
    if (item.created_by_agent_id or item.owner_agent_id) is not None and await _send_decision_card(item, spec):
        return
    async with agent_graph_caller(item, str(spec["integration"])) as _call:
        tool, arguments = tool_call(spec, text, subject=str(getattr(item, "title", "") or ""))
        sent, content = await _call(tool, arguments)
        if not sent and tool == _CHAT_TOOL and _SELF_RECIPIENT in content.lower():
            # The recipient is the sending account: its own chat is the 1:1.
            try:
                sent, content = await _call(_CHAT_MESSAGE_TOOL, {"chat_id": SELF_CHAT_ID, "message": text})
            except NotifyError as exc:
                raise PermanentNotifyError(
                    f"{spec.get('user')} is the sending account itself, and its own chat "
                    f"could not be used ({exc}); set payload.notify.chat_id to a Teams chat "
                    "instead"
                ) from exc
    if not sent:
        raise send_failure(content)


async def _bot_target(spec: Mapping[str, Any]) -> dict[str, str] | None:
    """The Teams bot's conversation for the ask's target, or ``None`` when the bot is not there."""
    from app.channels.teams_decision_delivery import bot_conversation, personal_bot_conversation

    if spec.get("channel") == "teams_channel":
        return await bot_conversation(str(spec.get("channel_id") or ""))
    if spec.get("chat_id"):
        if spec["chat_id"] == SELF_CHAT_ID:
            return None
        return await bot_conversation(str(spec["chat_id"]))
    return await personal_bot_conversation(str(spec.get("user") or ""))


async def _send_decision_card(item: Any, spec: Mapping[str, Any]) -> bool:
    """Send the item's open decision as the bot's card when the bot is in the target (#842, S9, I.2).

    ``False`` (the text goes through the agent's account as before) when the
    item waits for no decision, the bot is not in the target conversation, or
    Teams did not take the card.
    """
    if not getattr(item, "needs_human", False):
        return False
    from app.channels.teams_decision_delivery import send_decision_card
    from app.core.database import async_session
    from app.services.channel_notices import notice_language
    from app.services.decision_router import open_decision

    try:
        conversation = await _bot_target(spec)
        if conversation is None:
            return False
        async with async_session() as db:
            decision = await open_decision(db, "work_item", item.id)
            if decision is None:
                return False
            return await send_decision_card(db, decision, conversation, viewer=None, language=notice_language())
    except Exception as exc:
        logger.warning("Work item %s: decision card not sent: %s", item.id, format_exception_message(exc))
        return False
