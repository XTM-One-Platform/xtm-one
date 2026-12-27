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

"""The mail and the To Do tasks the platform itself wrote (``services/agent_posts.py``).

A mail an assignment's run sent or drafted never triggers that assignment; a task the
platform wrote is recognised by the ``todo_task_changed`` trigger.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from app.core.redis import redis_client
from app.core.utils import format_exception_message
from app.services.agent_posts import (
    AGENT_POST_TTL_SECONDS,
    agent_post_key,
    is_agent_post,
    posting_assignment,
    record_agent_post,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Mail: a draft is its Graph id; a send is what it is
# ---------------------------------------------------------------------------
#
# ``sendMail`` answers 202 with no body, and the copy Exchange files in Sent Items
# gets an id of its own, so a send is recorded as its subject and recipients, the
# time it was sent, the integration (mailbox) that sent it and the assignment whose
# run sent it. Nothing is added to the mail itself: a header or an extended property
# would travel to recipients.

MAIL_SEND_MATCH_SECONDS = 600
"""How far a message's ``sentDateTime`` may be from a recorded send and still be it."""


def mail_fingerprint(subject: object, recipients: Sequence[object]) -> str:
    """One mail's subject and To / Cc addresses, as the Sent Items copy repeats them."""
    addresses = sorted({str(a).strip().lower() for a in recipients if str(a or "").strip()})
    normalized = " ".join(str(subject or "").split()).lower()
    return hashlib.sha256("\n".join([normalized, *addresses]).encode("utf-8")).hexdigest()


def graph_recipient_addresses(message: dict[str, Any]) -> list[str]:
    """The To and Cc addresses of a Graph message resource (Bcc is not in a copy received)."""
    addresses: list[str] = []
    for field in ("toRecipients", "ccRecipients"):
        for recipient in message.get(field) or []:
            if isinstance(recipient, dict):
                address = (recipient.get("emailAddress") or {}).get("address")
                if isinstance(address, str):
                    addresses.append(address)
    return addresses


def _mail_send_key(integration_id: object, assignment_id: object, fingerprint: str) -> str:
    return agent_post_key("microsoft_mail_sent", str(integration_id), str(assignment_id), fingerprint)


# ---------------------------------------------------------------------------
# Microsoft To Do: a write is the task id and the lastModifiedDateTime it left
# ---------------------------------------------------------------------------
#
# Recorded for every write through the platform's To Do tools, in or out of an
# assignment run: the ``todo_task_changed`` trigger always skips its own
# assignment's writes (loop protection) and, with ``exclude_self``, every write
# the platform made. A delete is recorded with the stamp ``deleted``.

_TODO_KEY_PREFIX = "agent_todo_write"
#: Who wrote outside an assignment run (a chat, another tool path).
TODO_WRITER_PLATFORM = "platform"


def _todo_key(task_id: str) -> str:
    return f"{_TODO_KEY_PREFIX}:{task_id}"


async def record_todo_write(task: dict[str, Any]) -> None:
    """Remember a To Do task write the platform made (create, update, complete, delete). Never raises."""
    if not isinstance(task, dict):
        return
    task_id = str(task.get("id") or "")
    stamp = str(task.get("lastModifiedDateTime") or "")
    if not task_id or not stamp:
        return
    try:
        redis = await redis_client()
        key = _todo_key(task_id)
        await redis.hset(key, stamp, posting_assignment() or TODO_WRITER_PLATFORM)
        await redis.expire(key, AGENT_POST_TTL_SECONDS)
    except Exception as exc:
        logger.warning(
            "Could not record a To Do task write (a trigger may run on it): %s", format_exception_message(exc)
        )


async def todo_writer(redis: Any, task_id: object, stamp: object) -> str | None:
    """The assignment id (or ``platform``) that wrote this version of a task, ``None`` when no platform write did."""
    if redis is None or not task_id or not stamp:
        return None
    try:
        writer = await redis.hget(_todo_key(str(task_id)), str(stamp))
    except Exception as exc:
        logger.debug("To Do write lookup failed: %s", format_exception_message(exc))
        return None
    if isinstance(writer, bytes):
        writer = writer.decode("utf-8", "replace")
    return writer or None


async def is_own_todo_write(
    redis: Any, task_id: object, stamp: object, assignment_id: object, *, exclude_self: bool = False
) -> bool:
    """Whether a task change must not trigger *assignment_id*: its own run wrote it, or
    (*exclude_self*) any platform write did. ``False`` when it cannot be told."""
    writer = await todo_writer(redis: Any, task_id, stamp)
    if writer is None:
        return False
    return exclude_self or writer == str(assignment_id)


async def record_mail_draft(draft_id: object) -> None:
    """Record a draft the running assignment created (``POST /me/messages``, ``createReply``)."""
    await record_agent_post("microsoft_mail_draft", draft_id)


async def record_mail_send(
    integration_id: object, subject: object, recipients: list[object], *, now: float | None = None
) -> None:
    """Record a mail the running assignment sent through the integration's mailbox. Never raises."""
    assignment_id = posting_assignment()
    if not assignment_id or not integration_id or not recipients:
        return
    key = _mail_send_key(integration_id, assignment_id, mail_fingerprint(subject, recipients))
    sent_at = time.time() if now is None else now
    try:
        redis = await redis_client()
        await redis.zadd(key, {f"{sent_at:.3f}": sent_at})
        await redis.zremrangebyscore(key, "-inf", sent_at - AGENT_POST_TTL_SECONDS)
        await redis.expire(key, AGENT_POST_TTL_SECONDS)
    except Exception as exc:
        logger.warning(
            "Could not record an agent-sent mail (its assignment may run on it): %s",
            format_exception_message(exc),
        )


def _sent_epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


async def is_agent_mail(redis: Any, integration_id: object, message: dict[str, Any], assignment_id: object) -> bool:
    """The lookup of the Microsoft ``new_email`` poller. ``False`` when it cannot be told.

    A draft *assignment_id*'s run created, by its id; or a mail it sent through this
    mailbox, by its subject and To / Cc addresses and a ``sentDateTime`` within
    ``MAIL_SEND_MATCH_SECONDS`` of the recorded send.
    """
    if redis is None or not assignment_id or not isinstance(message, dict):
        return False
    if await is_agent_post(redis: Any, "microsoft_mail_draft", message.get("id"), assignment_id=assignment_id):
        return True
    sent_at = _sent_epoch(message.get("sentDateTime"))
    recipients = graph_recipient_addresses(message)
    if not integration_id or sent_at is None or not recipients:
        return False
    key = _mail_send_key(integration_id, assignment_id, mail_fingerprint(message.get("subject"), recipients))
    try:
        near = await redis.zcount(key, sent_at - MAIL_SEND_MATCH_SECONDS, sent_at + MAIL_SEND_MATCH_SECONDS)
    except Exception as exc:
        logger.debug("Agent mail lookup failed: %s", format_exception_message(exc))
        return False
    return bool(near)
