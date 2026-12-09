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

"""A long web chat turn hands the rest of its task to its agent's work-item inbox (#4520).

A chat turn holds no claim: a server stop cuts it, and although the cut turn
resumes from its checkpoint (``cut_turn_resume``), a task of tens of minutes
crosses several rollouts and the person watches every step of it. A work item
is claimed by an inbox run, released and dispatched again after a stop, and
its run checkpoints on its own terms.

* :func:`prepare_handoff` runs before the loop. It answers a
  :class:`ChatTurnHandoff` only for a person's web chat turn of an agent that
  has its own ``work_item`` inbox taking the item this module would write
  (owner, correlation prefix, priority floor: ``peer_inbox_takes``) for the
  same person, and with a threshold on. Any other turn answers ``None`` and
  keeps today's behaviour, the checkpoint resume included.
* :meth:`ChatTurnHandoff.should_yield` is the loop's ``should_yield``: past
  :attr:`tool_calls` calls or :attr:`minutes` of the turn, the loop stops at
  its next iteration boundary, where every call has its result
  (``HANDED_OFF_STOP_REASON``). Nothing is run twice: the boundary is after
  the results, and the item carries them.
* :meth:`ChatTurnHandoff.hand_off` writes the item: the request verbatim, the
  conversation link, the person's files, the calls made with their results,
  ``payload.chat_handoff``; the turn ends with :func:`handoff_reply`.
* :func:`deliver_result` posts the item's result back into the conversation
  once (``payload.chat_handoff.delivered_at``), when the item is done or
  cancelled. It stores a message in the conversation and sends nothing else,
  so no notification rule is crossed.

Best effort by contract: an item that cannot be written leaves the turn's
answer saying so, its work kept by the checkpoint.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: ``WorkItem.payload`` key of a handed-off chat turn.
PAYLOAD_KEY = "chat_handoff"
#: ``Agent.config`` key of the per-agent thresholds: ``{"tool_calls": N, "minutes": M}``.
AGENT_CONFIG_KEY = "chat_handoff"
#: The key namespace used when the inbox names no correlation prefix.
DEFAULT_KEY_PREFIX = "chat:"
#: The priorities tried, in order, against the inbox's priority floor.
_PRIORITIES = ("high", "urgent")
#: Bounds of what the item quotes.
_REQUEST_MAX_CHARS = 20_000
_RESULT_MAX_CHARS = 1_500
_PROGRESS_MAX_CHARS = 30_000
_MAX_FILES = 10


@dataclass(frozen=True)
class Thresholds:
    """When a turn hands off: either bound reached; ``0`` turns one off."""

    tool_calls: int
    minutes: int

    @property
    def on(self) -> bool:
        return self.tool_calls > 0 or self.minutes > 0


def thresholds_for(agent_config: object) -> Thresholds:
    """The platform settings, each overridden by the agent's ``config.chat_handoff``."""
    from app.core.config import settings

    tool_calls = int(getattr(settings, "chat_turn_handoff_tool_calls", 0) or 0)
    minutes = int(getattr(settings, "chat_turn_handoff_minutes", 0) or 0)
    override = agent_config.get(AGENT_CONFIG_KEY) if isinstance(agent_config, dict) else None
    if isinstance(override, dict):
        tool_calls = _non_negative(override.get("tool_calls"), tool_calls)
        minutes = _non_negative(override.get("minutes"), minutes)
    return Thresholds(tool_calls=max(0, tool_calls), minutes=max(0, minutes))


def _non_negative(value: object, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return max(0, int(value))


def count_tool_calls(work: Iterable[Any]) -> int:
    """The tool calls the turn's own messages made."""
    return sum(len(getattr(m, "tool_calls", None) or ()) for m in work if getattr(m, "role", None) == "assistant")


#: The part of every hand-off item's key that names it as one.
KEY_MARK = "chat-handoff-"


def handoff_key(prefix: str | None, conversation_id: object, user_message: str) -> str:
    """The item's key: the inbox's namespace, the conversation and the request."""
    digest = hashlib.sha256((user_message or "").encode("utf-8")).hexdigest()[:12]
    return f"{prefix or DEFAULT_KEY_PREFIX}{KEY_MARK}{str(conversation_id)[:8]}-{digest}"


def is_handoff_key(key: object) -> bool:
    """Whether *key* is a hand-off item's (the completion hook reads nothing else)."""
    return isinstance(key, str) and KEY_MARK in key


@dataclass(frozen=True)
class InboxRoute:
    """Where the item goes: its key and priority, taken by the agent's inbox."""

    correlation_key: str
    priority: str


def route_for(
    inboxes: Sequence[Any],
    *,
    agent_id: str,
    user_id: str,
    is_company_managed: bool,
    conversation_id: object,
    user_message: str,
) -> InboxRoute | None:
    """The key and priority one of the agent's own inboxes takes, for this person.

    An inbox of the agent that drains another person's queue would never see
    the person's item: only an inbox whose ``user_id`` is the person counts.
    """
    from app.services.consult_watchdog import peer_inbox_takes

    agent = str(agent_id).lower()
    for inbox in inboxes or ():
        if str(getattr(inbox, "owner_agent_id", "")).lower() != agent:
            continue
        if str(getattr(inbox, "user_id", "") or "") != str(user_id):
            continue
        key = handoff_key(getattr(inbox, "correlation_prefix", None), conversation_id, user_message)
        for priority in _PRIORITIES:
            if peer_inbox_takes(
                [inbox],
                owner_agent_id=agent,
                correlation_key=key,
                priority=priority,
                is_company_managed=is_company_managed,
            ):
                return InboxRoute(correlation_key=key, priority=priority)
    return None


@dataclass
class ChatTurnHandoff:
    """One web chat turn that may move to its agent's inbox."""

    agent_id: str
    agent_name: str
    is_company_managed: bool
    user_id: str
    conversation_id: str
    user_message: str
    route: InboxRoute
    thresholds: Thresholds
    file_ids: list[str] = field(default_factory=list)
    run_id: str | None = None
    started: float = field(default_factory=time.monotonic)
    tool_calls_at_yield: int = 0

    def should_yield(self, work: list[Any]) -> bool:
        """The loop's ``should_yield``: a threshold is reached."""
        calls = count_tool_calls(work)
        if self.thresholds.tool_calls and calls >= self.thresholds.tool_calls:
            self.tool_calls_at_yield = calls
            return True
        if self.thresholds.minutes and time.monotonic() - self.started >= self.thresholds.minutes * 60:
            self.tool_calls_at_yield = calls
            return True
        return False

    def description(self, work: Sequence[Any]) -> str:
        from app.services.channel_continuation import conversation_link

        minutes = (time.monotonic() - self.started) / 60
        return (
            f"A chat turn with {self.agent_name} passed its hand-off threshold "
            f"({self.tool_calls_at_yield} tool calls, {minutes:.0f} minutes) and moved here, "
            "where a server stop cannot lose it.\n\n"
            "Continue the task from where the turn stopped. The calls listed under "
            "'Done in the chat turn' already ran: use their results, never run them again. "
            "Complete this item with the WHOLE answer for the person as its result: "
            "it is posted back into the conversation.\n\n"
            f"- Conversation: {conversation_link(self.conversation_id)}\n"
            f"- Conversation id: {self.conversation_id}\n"
            f"- Chat turn run: {self.run_id or 'none'}\n\n"
            f"## Request (verbatim)\n\n{(self.user_message or '')[:_REQUEST_MAX_CHARS]}\n\n"
            f"## Done in the chat turn\n\n{progress_digest(work)}"
        )

    async def hand_off(self, work: Sequence[Any]) -> dict[str, Any] | None:
        """Write the item (dedupe on its key). ``None`` when it could not be written. Never raises."""
        try:
            from app.services.company_managed_writes import agent_writer
            from app.services.work_item import WorkItemOrigin, create_work_item

            headline = " ".join((self.user_message or "").split())[:80] or "chat request"
            return await create_work_item(
                user_id=self.user_id,
                title=f"Chat request moved to background: {headline}",
                description=self.description(work),
                owner_agent_id=self.agent_id,
                created_by_agent_id=self.agent_id,
                priority=self.route.priority,
                correlation_key=self.route.correlation_key,
                payload={
                    PAYLOAD_KEY: {
                        "conversation_id": self.conversation_id,
                        "agent_id": self.agent_id,
                        "tool_calls": self.tool_calls_at_yield,
                        "handed_at": datetime.now(UTC).isoformat(),
                    }
                },
                origin=WorkItemOrigin(conversation_id=self.conversation_id, run_id=self.run_id),
                attachment_file_ids=self.file_ids[:_MAX_FILES] or None,
                dedupe=True,
                dedupe_by="key",
                writer=agent_writer(is_company_managed=self.is_company_managed, agent_id=self.agent_id),
            )
        except Exception as exc:
            logger.warning(
                "Chat turn of conversation %s not handed off: %s",
                self.conversation_id,
                format_exception_message(exc),
            )
            return None


def progress_digest(work: Sequence[Any]) -> str:
    """The calls the turn made with the head of each result, within a bound."""
    results: dict[str, str] = {}
    for message in work:
        call_id = getattr(message, "tool_call_id", None)
        if getattr(message, "role", None) == "tool" and call_id:
            results[call_id] = str(getattr(message, "content", "") or "")
    lines: list[str] = []
    for message in work:
        if getattr(message, "role", None) != "assistant":
            continue
        for call in getattr(message, "tool_calls", None) or ():
            head = " ".join(results.get(call.id, "(no result recorded)").split())[:_RESULT_MAX_CHARS]
            lines.append(f"- {call.name}: {head}")
    if not lines:
        return "No tool call yet."
    text = "\n".join(lines)
    if len(text) > _PROGRESS_MAX_CHARS:
        text = "(older calls left out)\n" + text[-_PROGRESS_MAX_CHARS:]
    return text


def handoff_reply(item: dict[str, Any] | None) -> str:
    """What the turn answers once it handed off, or failed to."""
    if not item:
        return (
            "This task is taking long, and moving it to the background failed. "
            "Nothing is lost: the work done so far is kept. Say \"continue\" to go on here."
        )
    from app.services.decision_links import work_item_link

    key = item.get("correlation_key") or item.get("id")
    return (
        f"Moved to background: [{key}]({work_item_link(item.get('id'))}). "
        "The rest of this task runs as a work item, which a server restart does not lose. "
        "Its result is posted here when it is done."
    )


async def prepare_handoff(
    *,
    agent: Any,
    user_id: str,
    conversation_id: str | None,
    user_message: str,
    files: Sequence[Any] | None,
    run_id: str | None,
    web_turn: bool,
    delegation_depth: int,
    evaluation_mode: bool,
) -> ChatTurnHandoff | None:
    """The hand-off of this turn, or ``None`` when it keeps today's behaviour. Never raises."""
    from app.core.utils import safe_uuid

    if not web_turn or evaluation_mode or delegation_depth > 0 or not conversation_id:
        return None
    if safe_uuid(user_id) is None or agent is None:
        return None
    thresholds = thresholds_for(getattr(agent, "config", None))
    if not thresholds.on:
        return None
    try:
        from app.core.database import async_session
        from app.services.flow_triggers import load_flow_work_item_inboxes
        from app.services.work_item import load_assignment_inboxes

        async with async_session() as db:
            inboxes = [*await load_assignment_inboxes(db), *await load_flow_work_item_inboxes(db)]
    except Exception as exc:
        logger.debug("Inboxes not read for the chat hand-off: %s", format_exception_message(exc))
        return None
    route = route_for(
        inboxes,
        agent_id=str(agent.id),
        user_id=str(user_id),
        is_company_managed=bool(getattr(agent, "is_company_managed", False)),
        conversation_id=conversation_id,
        user_message=user_message,
    )
    if route is None:
        return None
    return ChatTurnHandoff(
        agent_id=str(agent.id),
        agent_name=str(getattr(agent, "name", "") or "the agent"),
        is_company_managed=bool(getattr(agent, "is_company_managed", False)),
        user_id=str(user_id),
        conversation_id=str(conversation_id),
        user_message=user_message or "",
        route=route,
        thresholds=thresholds,
        file_ids=[str(f.file_id) for f in files or () if getattr(f, "file_id", None)],
        run_id=run_id,
    )


def result_message(item: Any) -> str:
    """The message posted back into the conversation for a finished item."""
    status = getattr(item, "status", None)
    key = getattr(item, "correlation_key", None) or str(getattr(item, "id", ""))
    result = (getattr(item, "result", None) or "").strip()
    if status == "cancelled":
        lead = f"The background work {key} was cancelled."
        return f"{lead}\n\n{result}" if result else lead
    return result or f"The background work {key} is done, with no result written."


async def deliver_result(work_item_id: object) -> bool:
    """Post a finished hand-off item's result into its conversation, once. Never raises.

    ``True`` when a message was stored. The item row is locked while the
    message is written and ``delivered_at`` is stamped in the same commit, so
    two writers finishing it never post twice.
    """
    from app.core.utils import safe_uuid
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES

    wid = safe_uuid(str(work_item_id)) if work_item_id is not None else None
    if wid is None:
        return False
    try:
        from sqlalchemy import select

        from app.channels.router import store_message
        from app.core.database import async_session
        from app.models.chat import Conversation
        from app.models.work_item import WorkItem

        async with async_session() as db:
            item = (await db.execute(select(WorkItem).where(WorkItem.id == wid).with_for_update())).scalar_one_or_none()
            if item is None or item.status not in WORK_ITEM_TERMINAL_STATUSES:
                return False
            payload = item.payload if isinstance(item.payload, dict) else {}
            handoff = payload.get(PAYLOAD_KEY)
            if not isinstance(handoff, dict) or handoff.get("delivered_at"):
                return False
            conv_id = safe_uuid(str(handoff.get("conversation_id") or item.conversation_id or ""))
            conv = (
                (await db.execute(select(Conversation).where(Conversation.id == conv_id))).scalar_one_or_none()
                if conv_id
                else None
            )
            if conv is None or conv.user_id != item.user_id:
                return False
            text = result_message(item)
            message = await store_message(db, conv.id, role="assistant", content=text, channel=conv.channel or "web")
            await _attach_item_files(db, message, item, conv.id, text)
            item.payload = {
                **payload,
                PAYLOAD_KEY: {**handoff, "delivered_at": datetime.now(UTC).isoformat()},
            }
            await db.commit()
        logger.info("Hand-off item %s: result posted into conversation %s", wid, conv_id)
        return True
    except Exception as exc:
        logger.warning("Hand-off item %s: result not posted: %s", wid, format_exception_message(exc))
        return False


async def _attach_item_files(db: Any, message: Any, item: Any, conversation_id: Any, text: str) -> None:
    """The item's deliverables as files of the message; costs the chips, never the message."""
    ids = [str(i) for i in getattr(item, "attachment_file_ids", None) or ()]
    if not ids:
        return
    try:
        from app.services.sub_agent_files import attach_rows_to_message, deliverable_rows, load_attachment_rows

        rows = deliverable_rows(await load_attachment_rows(ids, conversation_id=conversation_id), text)
        if rows:
            await attach_rows_to_message(db, message, rows, conversation_id=conversation_id)
    except Exception as exc:
        logger.warning("Hand-off item %s: files not attached: %s", item.id, format_exception_message(exc))
