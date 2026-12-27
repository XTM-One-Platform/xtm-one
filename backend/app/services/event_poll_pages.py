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

"""What every poller of integration events shares: one page of new events, oldest first, and its cursor.

``services/event_poller.py`` dispatches the pages; each provider reads its own
(``integrations/poll_adapters/<provider>.py``).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

from app.models.assignment import Assignment

logger = logging.getLogger(__name__)

#: The channels a poll reads when the trigger names none, and the channel messages it dispatches.
MAX_DISCOVERED_CHANNELS = 20
CHANNEL_MESSAGE_PAGE = 20

CURSOR_TTL_SECONDS = 86400 * 30
_BACKLOG_NOTICE_TTL_SECONDS = 86400


@dataclass
class Page[T]:
    """The events one poll dispatches, oldest first, and where the cursor goes."""

    items: list[T]
    # The item whose timestamp the cursor moves to (``None``: nothing read).
    cursor: T | None
    # Events newer than the page are left for the next poll.
    more: bool
    # The whole page shares one timestamp with the events past it: those are not fetched.
    cut: bool


def oldest_page[T](ordered: list[T], instant: Callable[[T], Any], size: int) -> Page[T]:
    """The *size* oldest of *ordered* (sorted oldest first) and where the cursor goes.

    Every provider reads strictly after the cursor. It stops on the page's newest
    timestamp, or on the one before it when an event past the page shares that
    timestamp: the next poll then reads the page's events at that timestamp again,
    which the seen set skips, and the ones past the page.
    """
    taken, rest = ordered[:size], ordered[size:]
    if not taken:
        return Page([], None, False, False)
    newest = instant(taken[-1])
    if rest and instant(rest[0]) == newest:
        earlier = [item for item in taken if instant(item) < newest]
        if earlier:
            return Page(taken, earlier[-1], True, False)
        return Page(taken, taken[-1], True, True)
    return Page(taken, taken[-1], bool(rest), False)


_FRACTION_PAST_MICROSECONDS = re.compile(r"(\.\d{6})\d+")


def iso_instant(value: object) -> datetime:
    """A Graph timestamp as an aware datetime; the oldest one possible when unreadable.

    Graph writes up to seven fractional digits, one more than a datetime holds.
    """
    try:
        parsed = datetime.fromisoformat(_FRACTION_PAST_MICROSECONDS.sub(r"\1", str(value)))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class HeldCursor:
    """The Redis a provider poller gets, holding back its write of the cursor.

    Every provider poller moves ``event_cursor:<assignment>`` past what it fetched
    before the poller dispatches any of it. Held here, the move is only written
    once the batch was dispatched, so a worker killed in between fetches the batch
    again. Everything else goes to Redis.
    """

    def __init__(self, redis: Redis, cursor_key: str, cursor: str | None):
        self._redis = redis
        self._cursor_key = cursor_key
        self.cursor = cursor
        # The provider has more new events past the page (``note_backlog``).
        self.more = False

    def __getattr__(self, name: str):
        return getattr(self._redis, name)

    async def get(self, key: str):
        if key == self._cursor_key:
            return self.cursor
        return await self._redis.get(key)

    async def set(self, key: str, value, *args, **kwargs):
        if key == self._cursor_key:
            self.cursor = value
            return True
        return await self._redis.set(key, value, *args, **kwargs)


async def restore_cursor(redis: Redis, cursor_key: str, value: str | None) -> None:
    if value is None:
        await redis.delete(cursor_key)
    else:
        await redis.set(cursor_key, value, ex=CURSOR_TTL_SECONDS)


async def note_backlog(redis: Redis, wf: Assignment, source: str, more: bool) -> None:
    """Log once when a poll leaves new events at the provider for the next ones."""
    if isinstance(redis, HeldCursor):
        # The poll reads the next page at once.
        redis.more = redis.more or more
    key = f"event_backlog:{wf.id}"
    try:
        if not more:
            await redis.delete(key)
        elif await redis.set(key, "1", ex=_BACKLOG_NOTICE_TTL_SECONDS, nx=True):
            logger.info(
                "Integration-event assignment %s: %s has more new events than one page "
                "holds - the poll reads them page after page, oldest first",
                wf.id,
                source,
            )
    except Exception as exc:
        logger.debug("Could not record the event backlog of assignment %s: %r", wf.id, exc)


def log_unfetched(wf: Assignment, source: str, reason: str) -> None:
    """The one case a poll loses events: say which source, and why."""
    logger.warning(
        "Integration-event assignment %s: %s %s, so some of its new events are not fetched",
        wf.id,
        source,
        reason,
    )


def log_page_cut(wf: Assignment, source: str, page: Page) -> None:
    if page.cut:
        log_unfetched(wf, source, f"has more than {len(page.items)} new events sharing one timestamp")


async def seed_from_now(redis: Redis, cursor_key: str) -> list[dict]:
    """A trigger of the event types added with Graph subscriptions starts from now:
    its first poll runs nothing, so enabling one never replays the history."""
    await redis.set(cursor_key, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), ex=CURSOR_TTL_SECONDS)
    return []
