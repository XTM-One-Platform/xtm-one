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

"""Messages an assignment's own run posted, so it never triggers itself on them.

An agent that answers in Slack or Teams posts through the integration's token (or a
channel bot's), so its message reads to the poller and to the Slack events endpoint
like any other new message in the channel - and a ``new_slack_message`` /
``new_teams_message`` assignment watching that channel would run on its own reply,
again and again. Every tool or adapter that posts a message records the message's
identity here when the post succeeds, together with the assignment whose run posted
it; both read paths skip a recorded message for THAT assignment only, through the
one lookup of each provider. What identifies a message is the provider's own: its
adapter (``slack_posts``, ``teams_chat_posts``, ``microsoft_posts``) names it and
stores it here.

Everything else triggers exactly as before: a message a person typed, a chat reply, a
channel bot's answer outside an assignment run, and a post another assignment made
(an assignment watching a channel another one writes to keeps running on it). A post
made outside an assignment run is not recorded at all. The same holds for the mail an
assignment's run sends or drafts through a Microsoft mailbox, which the ``new_email``
poller would otherwise read back from Sent Items and Drafts.

Fail-open both ways: a store failure never blocks a post (the record is logged and
dropped) and never drops a message (an unreadable record reads as "not its own post").
"""

from __future__ import annotations

import logging
from contextvars import ContextVar

from app.core.redis import redis_client
from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

AGENT_POST_TTL_SECONDS = 86400 * 7
"""How long a posted message is remembered: the seen-set claim window.

Far past a provider's retries (minutes) and the pollers' 5-minute cadence, and as long as
the window inside which a message can still reach a trigger without being claimed.
"""

_KEY_PREFIX = "agent_post"

_posting_assignment: ContextVar[str | None] = ContextVar("posting_assignment", default=None)


def set_posting_assignment(assignment_id: object | None):
    """Bind the assignment whose run is executing; returns the token to reset."""
    return _posting_assignment.set(str(assignment_id) if assignment_id else None)


def reset_posting_assignment(token) -> None:
    _posting_assignment.reset(token)


def posting_assignment() -> str | None:
    """The assignment whose run is executing in this context, if any."""
    return _posting_assignment.get()


def agent_post_key(provider: str, *parts: str) -> str:
    """The Redis key naming one message an assignment's run posted."""
    return ":".join((_KEY_PREFIX, provider, *parts))


async def record_agent_post(provider: str, *parts: object) -> None:
    """Remember a message the running assignment posted. Never raises."""
    assignment_id = posting_assignment()
    if not assignment_id:
        return
    names = [str(p) for p in parts if p]
    if len(names) != len(parts):
        return
    try:
        redis = await redis_client()
        await redis.set(agent_post_key(provider, *names), assignment_id, ex=AGENT_POST_TTL_SECONDS)
    except Exception as exc:
        logger.warning(
            "Could not record an agent-posted %s message (its assignment may run on it): %s",
            provider,
            format_exception_message(exc),
        )


async def is_agent_post(redis, provider: str, *parts: object, assignment_id: object) -> bool:
    """Whether *assignment_id*'s own run posted a message. ``False`` when it cannot be told."""
    names = [str(p) for p in parts if p]
    if redis is None or not assignment_id or len(names) != len(parts):
        return False
    try:
        poster = await redis.get(agent_post_key(provider, *names))
    except Exception as exc:
        logger.debug("Agent post lookup failed (%s): %s", provider, format_exception_message(exc))
        return False
    if isinstance(poster, bytes):
        poster = poster.decode("utf-8", "replace")
    return poster == str(assignment_id)
