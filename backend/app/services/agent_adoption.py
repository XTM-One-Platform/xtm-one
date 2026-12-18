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

"""AI adoption of one agent: who uses it, how much, and who it reaches.

Serves the Adoption view of the agent Observability tab
(``GET /api/v1/agents/{agent_id}/adoption``). Every figure is read from the
agent's own conversations, feedback and agentic quota counters; nothing is
stored. The trace-backed figures (cost, requests) stay with the trace
analytics endpoints, which the page reads beside this one.

Activity is counted the way the agent Observability summary counts messages
(``api/v1/traces._load_quota_message_metrics``): **user** messages of the
conversations currently routed to the agent (``Conversation.agent_id``).
Anonymous conversations (a public widget, an unlinked channel sender) have
no person behind them: they count in ``anonymous_messages`` and never in the
per-user figures.

The per-user figures are activity only (messages, conversations, feedback),
the same facts the agent's Chats tab already shows its audience. Per-user
spend stays a governance view of the trace analytics (administrators and a
group's managers).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Date, Select, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.chat import Conversation, Message, MessageFeedback
from app.models.group import GroupMember
from app.models.quota import QuotaUsage
from app.models.user import User

#: How many users the top, least-active and not-using lists carry.
RANKED_USERS_LIMIT = 10

#: The most active users the response lists in full.
USERS_LIMIT = 500

#: The most users with access but no activity the response names.
INACTIVE_USERS_LIMIT = 50

AUDIENCE_COMPANY = "company"
AUDIENCE_SHARED = "shared"
AUDIENCE_PRIVATE = "private"


@dataclass
class UserActivity:
    """One person's activity with the agent in the window."""

    user_id: uuid.UUID
    messages: int = 0
    conversations: int = 0
    feedback_positive: int = 0
    feedback_negative: int = 0
    last_active_at: datetime | None = None
    first_seen_at: datetime | None = None


@dataclass
class Audience:
    """Who may use the agent: everyone, or its owner and grantees."""

    scope: str
    #: The active users who may use it; ``None`` for a company-wide agent
    #: (every active user, counted in ``size``).
    user_ids: set[uuid.UUID] | None = field(default=None)
    size: int = 0


# ---------------------------------------------------------------------------
# Pure rules (unit-tested without a database)
# ---------------------------------------------------------------------------


def period_bounds(period_key: str) -> tuple[date, date] | None:
    """The ``[start, end)`` days a quota period key covers, or None when unreadable.

    Keys are ``YYYY`` (yearly), ``YYYY-MM`` (monthly) or ``YYYY-MM-DD`` (daily),
    as ``services/quota._current_period_key`` writes them.
    """
    try:
        if len(period_key) == 10:
            start = date.fromisoformat(period_key)
            return start, start + timedelta(days=1)
        if len(period_key) == 7:
            year, month = (int(part) for part in period_key.split("-"))
            start = date(year, month, 1)
            end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
            return start, end
        if len(period_key) == 4:
            year = int(period_key)
            return date(year, 1, 1), date(year + 1, 1, 1)
    except ValueError:
        return None
    return None


def agentic_executions_in_window(rows: Iterable[tuple[str, int]], start: datetime) -> tuple[int, date]:
    """Agentic executions of the quota periods overlapping the window.

    The per-agent counters are kept per quota period, monthly by default, so a
    window cannot be cut inside a period: every period that ends after the
    window starts is counted whole. Returns the count and the day it is
    counted from (the earliest included period's first day, the window's own
    first day when nothing was counted), so the page can say "since".
    """
    window_day = start.astimezone(UTC).date()
    total = 0
    since = window_day
    for period_key, count in rows:
        bounds = period_bounds(period_key)
        if bounds is None or bounds[1] <= window_day:
            continue
        total += int(count or 0)
        since = min(since, bounds[0])
    return total, since


def adoption_rate(active_ids: Iterable[uuid.UUID], audience: Audience) -> float | None:
    """The share (0-1) of the agent's audience active in the window, or None for no audience.

    Only people of the audience count: a channel sender with no grant is
    activity, not adoption.
    """
    if audience.size <= 0:
        return None
    active = set(active_ids)
    reached = len(active) if audience.user_ids is None else len(audience.user_ids & active)
    return min(1.0, reached / audience.size)


def rank_users(activity: Iterable[UserActivity], *, ascending: bool = False) -> list[UserActivity]:
    """Users by messages, then conversations, then the most recent activity.

    ``ascending`` gives the least active first (the most recent still first on
    a tie, so the order is stable from either end).
    """

    def key(item: UserActivity) -> tuple[int, int, float]:
        last = item.last_active_at.timestamp() if item.last_active_at else 0.0
        if ascending:
            return (item.messages, item.conversations, -last)
        return (-item.messages, -item.conversations, -last)

    return sorted(activity, key=key)


def change_ratio(current: int, previous: int) -> float | None:
    """``current`` against ``previous`` as a signed ratio, or None when there was nothing before."""
    if previous <= 0:
        return None
    return (current - previous) / previous


def _parse_uuids(values: Iterable[Any] | None) -> set[uuid.UUID]:
    parsed: set[uuid.UUID] = set()
    for value in values or []:
        try:
            parsed.add(uuid.UUID(str(value)))
        except (TypeError, ValueError):
            continue
    return parsed


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def _user_messages(agent_id: uuid.UUID) -> Select[Any]:
    """The agent's user messages: the base of every activity figure."""
    return (
        select()
        .select_from(Message)
        .join(Conversation, Message.conversation_id == Conversation.id)
        .where(Conversation.agent_id == agent_id, Message.role == "user")
    )


async def resolve_audience(db: AsyncSession, agent: Agent) -> Audience:
    """The active users who may use *agent*: company-wide, or owner plus user and group grants."""
    if agent.is_company_managed and not getattr(agent, "access_restricted", False):
        size = (await db.execute(select(func.count(User.id)).where(User.is_active.is_(True)))).scalar() or 0
        return Audience(scope=AUDIENCE_COMPANY, user_ids=None, size=int(size))

    user_grants = _parse_uuids(agent.shared_user_ids)
    group_ids = _parse_uuids(agent.shared_group_ids)
    # A restricted company agent is shared with its grants alone.
    shared = bool(user_grants or group_ids or agent.is_company_managed)
    candidates = set(user_grants)
    if agent.user_id is not None:
        candidates.add(agent.user_id)
    if group_ids:
        rows = await db.execute(select(GroupMember.user_id).where(GroupMember.group_id.in_(group_ids)))
        candidates.update(row[0] for row in rows)
    active: set[uuid.UUID] = set()
    if candidates:
        rows = await db.execute(select(User.id).where(User.id.in_(candidates), User.is_active.is_(True)))
        active = {row[0] for row in rows}
    return Audience(scope=AUDIENCE_SHARED if shared else AUDIENCE_PRIVATE, user_ids=active, size=len(active))


async def _activity_by_user(
    db: AsyncSession, agent_id: uuid.UUID, start: datetime, end: datetime
) -> dict[uuid.UUID, UserActivity]:
    statement = (
        _user_messages(agent_id)
        .add_columns(
            Conversation.user_id,
            func.count(Message.id),
            func.count(func.distinct(Conversation.id)),
            func.max(Message.created_at),
        )
        .where(
            Conversation.user_id.is_not(None),
            Message.created_at >= start,
            Message.created_at < end,
        )
        .group_by(Conversation.user_id)
    )
    activity: dict[uuid.UUID, UserActivity] = {}
    for user_id, messages, conversations, last_active in await db.execute(statement):
        activity[user_id] = UserActivity(
            user_id=user_id,
            messages=int(messages or 0),
            conversations=int(conversations or 0),
            last_active_at=last_active,
        )
    return activity


async def _first_and_last_seen(
    db: AsyncSession, agent_id: uuid.UUID, end: datetime
) -> dict[uuid.UUID, tuple[datetime, datetime]]:
    """Every identified user's first and last message to the agent, before *end*."""
    statement = (
        _user_messages(agent_id)
        .add_columns(
            Conversation.user_id,
            func.min(Message.created_at),
            func.max(Message.created_at),
        )
        .where(Conversation.user_id.is_not(None), Message.created_at < end)
        .group_by(Conversation.user_id)
    )
    return {user_id: (first, last) for user_id, first, last in await db.execute(statement)}


async def _totals(db: AsyncSession, agent_id: uuid.UUID, start: datetime, end: datetime) -> dict[str, int]:
    """Messages, conversations and distinct users of a window, anonymous messages apart."""
    identified = Conversation.user_id.is_not(None)
    statement = (
        _user_messages(agent_id)
        .add_columns(
            func.count(case((identified, Message.id))),
            func.count(func.distinct(case((identified, Conversation.id)))),
            func.count(func.distinct(Conversation.user_id)),
            func.count(case((Conversation.user_id.is_(None), Message.id))),
        )
        .where(Message.created_at >= start, Message.created_at < end)
    )
    messages, conversations, users, anonymous = (await db.execute(statement)).one()
    return {
        "messages": int(messages or 0),
        "conversations": int(conversations or 0),
        "users": int(users or 0),
        "anonymous_messages": int(anonymous or 0),
    }


async def _feedback(
    db: AsyncSession, agent_id: uuid.UUID, start: datetime, end: datetime
) -> tuple[dict[str, int], dict[uuid.UUID, tuple[int, int]]]:
    """The window's ratings of the agent's answers: totals, and per rating user."""
    positive = MessageFeedback.rating == "positive"
    negative = MessageFeedback.rating == "negative"
    has_comment = func.length(func.trim(func.coalesce(MessageFeedback.comment, ""))) > 0
    statement = (
        select(
            MessageFeedback.user_id,
            func.count(case((positive, MessageFeedback.id))),
            func.count(case((negative, MessageFeedback.id))),
            func.count(case((has_comment, MessageFeedback.id))),
        )
        .join(Message, MessageFeedback.message_id == Message.id)
        .join(Conversation, Message.conversation_id == Conversation.id)
        .where(
            Conversation.agent_id == agent_id,
            MessageFeedback.created_at >= start,
            MessageFeedback.created_at < end,
        )
        .group_by(MessageFeedback.user_id)
    )
    totals = {"positive": 0, "negative": 0, "comments": 0}
    per_user: dict[uuid.UUID, tuple[int, int]] = {}
    for user_id, pos, neg, comments in await db.execute(statement):
        totals["positive"] += int(pos or 0)
        totals["negative"] += int(neg or 0)
        totals["comments"] += int(comments or 0)
        per_user[user_id] = (int(pos or 0), int(neg or 0))
    return totals, per_user


async def _channels(db: AsyncSession, agent_id: uuid.UUID, start: datetime, end: datetime) -> list[dict[str, Any]]:
    statement = (
        _user_messages(agent_id)
        .add_columns(
            Conversation.channel,
            func.count(Message.id),
            func.count(func.distinct(Conversation.id)),
            func.count(func.distinct(Conversation.user_id)),
        )
        .where(Message.created_at >= start, Message.created_at < end)
        .group_by(Conversation.channel)
    )
    rows = [
        {"channel": channel, "messages": int(messages or 0), "conversations": int(convs or 0), "users": int(users or 0)}
        for channel, messages, convs, users in await db.execute(statement)
    ]
    return sorted(rows, key=lambda row: (-row["messages"], row["channel"]))


async def _daily(db: AsyncSession, agent_id: uuid.UUID, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """One point per UTC day of the window: active users and user messages (missing days are zero)."""
    day = cast(func.timezone("UTC", Message.created_at), Date)
    statement = (
        _user_messages(agent_id)
        .add_columns(day, func.count(func.distinct(Conversation.user_id)), func.count(Message.id))
        .where(Message.created_at >= start, Message.created_at < end)
        .group_by(day)
    )
    found = {row_day: (int(users or 0), int(messages or 0)) for row_day, users, messages in await db.execute(statement)}
    points = []
    current = start.astimezone(UTC).date()
    last = end.astimezone(UTC).date()
    while current <= last:
        users, messages = found.get(current, (0, 0))
        points.append({"date": current.isoformat(), "active_users": users, "messages": messages})
        current += timedelta(days=1)
    return points


async def _agentic_executions(db: AsyncSession, agent_id: uuid.UUID, start: datetime) -> tuple[int, date]:
    statement = (
        select(QuotaUsage.period, func.coalesce(func.sum(QuotaUsage.count), 0))
        .where(
            QuotaUsage.usage_type == "agentic",
            QuotaUsage.model.is_(None),
            QuotaUsage.agent_id == agent_id,
        )
        .group_by(QuotaUsage.period)
    )
    rows = [(period, int(count or 0)) for period, count in await db.execute(statement)]
    return agentic_executions_in_window(rows, start)


async def _names(db: AsyncSession, user_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, dict[str, Any]]:
    ids = list(set(user_ids))
    if not ids:
        return {}
    rows = await db.execute(select(User.id, User.full_name, User.email, User.is_active).where(User.id.in_(ids)))
    return {
        uid: {"name": name or email, "email": email, "is_active": bool(active)} for uid, name, email, active in rows
    }


def _user_row(item: UserActivity, names: dict[uuid.UUID, dict[str, Any]]) -> dict[str, Any]:
    info = names.get(item.user_id, {})
    return {
        "user_id": str(item.user_id),
        "name": info.get("name") or str(item.user_id),
        "email": info.get("email"),
        "is_active": info.get("is_active", False),
        "messages": item.messages,
        "conversations": item.conversations,
        "feedback_positive": item.feedback_positive,
        "feedback_negative": item.feedback_negative,
        "last_active_at": item.last_active_at.isoformat() if item.last_active_at else None,
        "first_seen_at": item.first_seen_at.isoformat() if item.first_seen_at else None,
    }


async def agent_adoption(
    db: AsyncSession,
    agent: Agent,
    *,
    start: datetime,
    end: datetime,
    prev_start: datetime,
    prev_end: datetime,
) -> dict[str, Any]:
    """Every adoption figure of *agent* for ``[start, end)``, against ``[prev_start, prev_end)``."""
    agent_id = agent.id
    current = await _totals(db, agent_id, start, end)
    previous = await _totals(db, agent_id, prev_start, prev_end)
    seen = await _first_and_last_seen(db, agent_id, end)
    feedback, feedback_by_user = await _feedback(db, agent_id, start, end)
    activity = {
        user_id: replace(
            item,
            feedback_positive=feedback_by_user.get(user_id, (0, 0))[0],
            feedback_negative=feedback_by_user.get(user_id, (0, 0))[1],
            first_seen_at=seen.get(user_id, (None, None))[0],
        )
        for user_id, item in (await _activity_by_user(db, agent_id, start, end)).items()
    }

    audience = await resolve_audience(db, agent)
    active_ids = set(activity)
    new_users = sum(1 for first, _ in (seen[uid] for uid in active_ids if uid in seen) if first >= start)
    # Used the agent before the window, not during it.
    lapsed_ids = {uid for uid, (_, last) in seen.items() if last < start}

    inactive_count: int
    inactive_ids: list[uuid.UUID] = []
    if audience.user_ids is None:
        inactive_count = max(0, audience.size - len(active_ids))
    else:
        not_active = audience.user_ids - active_ids
        inactive_count = len(not_active)
        inactive_ids = list(not_active)

    ranked = rank_users(activity.values())
    least = rank_users(activity.values(), ascending=True)
    names = await _names(db, [*active_ids, *inactive_ids])

    def _inactive_row(user_id: uuid.UUID) -> dict[str, Any]:
        info = names.get(user_id, {})
        last = seen.get(user_id, (None, None))[1]
        return {
            "user_id": str(user_id),
            "name": info.get("name") or str(user_id),
            "email": info.get("email"),
            "last_active_at": last.isoformat() if last else None,
        }

    inactive_rows = sorted((_inactive_row(uid) for uid in inactive_ids), key=lambda row: str(row["name"]).lower())

    agentic_executions, agentic_executions_since = await _agentic_executions(db, agent_id, start)
    feedback_total = feedback["positive"] + feedback["negative"]
    active_count = len(active_ids)
    return {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "audience_scope": audience.scope,
        "users_with_access": audience.size,
        "active_users": active_count,
        "prev_active_users": previous["users"],
        "active_users_change": change_ratio(active_count, previous["users"]),
        "new_users": new_users,
        "lapsed_users": len(lapsed_ids),
        "lifetime_users": len(seen),
        "adoption_rate": adoption_rate(active_ids, audience),
        "inactive_users_count": inactive_count,
        "inactive_users": inactive_rows[:INACTIVE_USERS_LIMIT],
        "messages": current["messages"],
        "prev_messages": previous["messages"],
        "messages_change": change_ratio(current["messages"], previous["messages"]),
        "anonymous_messages": current["anonymous_messages"],
        "conversations": current["conversations"],
        "prev_conversations": previous["conversations"],
        "avg_messages_per_user": (current["messages"] / active_count) if active_count else None,
        "feedback_positive": feedback["positive"],
        "feedback_negative": feedback["negative"],
        "feedback_comments": feedback["comments"],
        "satisfaction_rate": (feedback["positive"] / feedback_total) if feedback_total else None,
        "feedback_rate": (feedback_total / current["messages"]) if current["messages"] else None,
        "agentic_executions": agentic_executions,
        "agentic_executions_since": agentic_executions_since.isoformat(),
        "top_users": [_user_row(item, names) for item in ranked[:RANKED_USERS_LIMIT]],
        "least_active_users": [_user_row(item, names) for item in least[:RANKED_USERS_LIMIT]],
        "users": [_user_row(item, names) for item in ranked[:USERS_LIMIT]],
        "users_total": active_count,
        "channels": await _channels(db, agent_id, start, end),
        "daily": await _daily(db, agent_id, start, end),
    }
