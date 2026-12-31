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

"""Tell the people concerned that an agentic quota is nearly or fully spent.

Two notices, one mechanism (a Redis ``SET NX`` decides who sends, a bell entry
is the message):

* **The owner's quota** (:func:`notify_owner_quota_level`, #6650, #7490). What
  the owner of an agent starts, and what its schedules and events start, counts
  on their quota, never what other people start; an administrator can move the
  schedules and events to the quota of the agent's carrier. Whoever's quota it
  is (``agent_carriers.paid_agents``) is told once per quota window when it
  passes 80%, and once when it is spent, with the agents that used most of it.
  The figures are their own counters and go to them alone. Read after each
  charge and at each refusal (``quota.py``). An account no agent counts on gets
  nothing: its composer shows its quota.
* **An agent that stopped** (:func:`notify_quota_exhausted_once`). When a quota
  is exhausted, the agent's deliveries are dropped without a run
  (``assignment_engine._drop_delivery_over_quota``) and its queued runs end
  ``skipped`` at dequeue. Both are quiet by design: no run, no ``run.failed``.
  The first refusal of the day (UTC) for an agent tells every active platform
  administrator, naming the assignment that met the refusal, and the agent's
  owner too, except the person the notice above is for.

A Redis that cannot answer sends nothing: a refusal storm must never become a
notification storm. Delivery uses :func:`app.services.notify.notify_web_user`
in a session of its own, so the caller's transaction is never touched, and
never raises.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.core.utils import format_exception_message

if TYPE_CHECKING:
    from app.services.quota import QuotaExceededError

logger = logging.getLogger(__name__)

NOTICE_KEY_PREFIX = "assignment:quota_exhausted_notified:"
#: A day and an hour: the key of a day expires after that day is over.
NOTICE_TTL_SECONDS = 25 * 3600
NOTIFICATION_SOURCE = "agentic_quota_exhausted"
SOURCE_LABEL = "Agentic quota"
_REDIS_TIMEOUT_SECONDS = 0.5

#: Outside ``quota:usage:``, whose every key is read as a counter by the flush.
OWNER_NOTICE_KEY_PREFIX = "quota:owner_notified:"
WARNING_SOURCE = "agentic_quota_warning"
#: The share of the limit the owner is warned at, in percent.
WARNING_PERCENT = 80
LEVEL_WARNING = "warning"
LEVEL_EXHAUSTED = "exhausted"
#: How long a notice is claimed before it is sent: one that was not (no agent
#: owned yet, a failed delivery) is tried again after it.
_CLAIM_SECONDS = 3600
#: The agents a notice names.
_TOP_AGENTS = 3
_PERIOD_WORDS = {"daily": "today", "monthly": "this month", "yearly": "this year"}


def notice_key(agent_id: Any, now: datetime | None = None) -> str:
    """The Redis key that marks *agent_id*'s notice of the UTC day of *now* as sent."""
    day = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%d")
    return f"{NOTICE_KEY_PREFIX}{agent_id}:{day}"


def owner_notice_key(user_id: Any, level: str, period_key: str) -> str:
    """The Redis key that marks *user_id*'s notice of *level* as sent in the window *period_key*."""
    return f"{OWNER_NOTICE_KEY_PREFIX}{user_id}:{level}:{period_key}"


async def forget_owner_notices(redis: Any, user_id: Any) -> None:
    """Let *user_id* be told again in the current windows: an administrator reset their usage."""
    from app.services.quota import QUOTA_VIEW_PERIODS, _current_period_key

    await redis.delete(
        *(
            owner_notice_key(user_id, level, _current_period_key(period))
            for level in (LEVEL_WARNING, LEVEL_EXHAUSTED)
            for period in QUOTA_VIEW_PERIODS
        )
    )


def quota_level(used: int, limit: int | None) -> str | None:
    """The notice *used* of *limit* calls for; ``None`` below the warning share or with no limit to spend."""
    if not limit or limit < 0:
        return None
    if used >= limit:
        return LEVEL_EXHAUSTED
    return LEVEL_WARNING if used * 100 >= limit * WARNING_PERCENT else None


async def _first_of_the_day(agent_id: Any, now: datetime | None) -> bool:
    """Whether this call takes the agent's notice of the day; ``False`` when Redis cannot answer."""
    try:
        from app.core.redis import redis_client

        redis = await asyncio.wait_for(redis_client(), _REDIS_TIMEOUT_SECONDS)
        taken = await asyncio.wait_for(
            redis.set(notice_key(agent_id, now), "1", nx=True, ex=NOTICE_TTL_SECONDS),
            _REDIS_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.debug("Quota exhausted notice not taken for agent %s: %s", agent_id, format_exception_message(exc))
        return False
    return bool(taken)


async def _admin_ids(db: Any) -> list[str]:
    """Every active platform administrator's id."""
    from sqlalchemy import select

    from app.models.user import User

    rows = (await db.execute(select(User.id).where(User.role == "admin", User.is_active.is_(True)))).scalars().all()
    return [str(user_id) for user_id in rows]


def _recipients(owner_id: Any, admin_ids: list[str]) -> list[str]:
    """The owner first, then the administrators, each once."""
    seen: list[str] = [str(owner_id)] if owner_id else []
    for user_id in admin_ids:
        if user_id not in seen:
            seen.append(user_id)
    return seen


async def _top_agents(
    redis: Any, names: dict[uuid.UUID, str], user_id: uuid.UUID, period_key: str
) -> list[tuple[str, int]]:
    """The agents of *names* that used most of *user_id*'s quota in the window, the first first."""
    from app.services.quota import _usage_key

    ids = list(names)
    counts = await redis.mget([_usage_key(user_id, "agentic", None, period_key, agent_id) for agent_id in ids])
    used = [(names[agent_id], int(count)) for agent_id, count in zip(ids, counts, strict=True) if count]
    return sorted((item for item in used if item[1] > 0), key=lambda item: (-item[1], item[0]))[:_TOP_AGENTS]


def _figure(value: int) -> str:
    """A count as the quotas page draws it: "921", then "1.2K" from 1,000."""
    from app.services.fleet_datasheet import compact_figure

    return compact_figure(value) or str(value)


def _used_of(used: int, limit: int | None, period: str) -> str:
    """The figures of a notice, one form for all of them: "4K of 5K this year"."""
    return f"{_figure(used)} of {_figure(limit or 0)} {_PERIOD_WORDS.get(period, _PERIOD_WORDS['monthly'])}"


async def notify_owner_quota_level(
    redis: Any,
    user_id: Any,
    *,
    used: int,
    limit: int | None,
    period: str,
    period_key: str,
) -> bool:
    """Tell *user_id* their quota is nearly or fully spent, once per level and window; whether it was sent. Never raises."""
    level = quota_level(used, limit)
    if level is None:
        return False
    key = owner_notice_key(user_id, level, period_key)
    try:
        if not await redis.set(key, "1", nx=True, ex=_CLAIM_SECONDS):
            return False
        from app.core.database import async_session
        from app.services.agent_carriers import paid_agents
        from app.services.notify import notify_web_user
        from app.services.quota import _utcnow, seconds_until_period_reset

        owner = uuid.UUID(str(user_id))
        async with async_session() as db:
            paid = await paid_agents(db, owner)
            if not paid:
                return False
            agents = await _top_agents(redis, paid, owner, period_key)
            now = _utcnow()
            left = seconds_until_period_reset(period, now)
            # Whole seconds, rounded down: one more lands on the day the quota is back, not the eve.
            resets = (now + timedelta(seconds=left + 1)).strftime("%Y-%m-%d")
            # The bell gives a title and a summary one line each: the figures
            # and the agents come first, the explanation last.
            spent = _used_of(used, limit, period)
            most = ", ".join(f"{name} ({_figure(count)})" for name, count in agents)
            lead = f"Most used by {most}. " if agents else ""
            tail = "What other people start counts on their own quota."
            if level == LEVEL_EXHAUSTED:
                title = f"Quota spent: {spent}"
                summary = (
                    f"{lead}You cannot start agents, and the schedules and events that count on your quota start "
                    f"nothing, until it resets on {resets} (UTC) or an administrator raises it. {tail}"
                )
                extra = {"notification_source": NOTIFICATION_SOURCE, "path": "/profile/quotas"}
            else:
                title = f"Quota {used * 100 // (limit or 1)}% spent: {spent}"
                summary = (
                    f"{lead}Once it is spent, you cannot start agents, and the schedules and events that count on "
                    f"your quota start nothing, until {resets} (UTC). {tail}"
                )
                extra = {"notification_source": WARNING_SOURCE, "path": "/profile/quotas"}
            await notify_web_user(
                db, str(owner), title=title, summary=summary, source_label=SOURCE_LABEL, extra_data=extra
            )
            await db.commit()
        # Sent: held past the end of the window.
        await redis.expire(key, left + 3600)
        return True
    except Exception as exc:
        logger.warning("Quota notice for user %s could not be sent: %s", user_id, format_exception_message(exc))
        return False


async def notify_quota_exhausted_once(
    assignment: Any,
    agent: Any,
    refusal: QuotaExceededError,
    *,
    where: str,
    payer_told: uuid.UUID | None = None,
    now: datetime | None = None,
) -> bool:
    """Send the agent's quota notice of the day if this is its first refusal; whether it was sent.

    *where* says which path met the refusal (``"delivery"``: a webhook or
    integration event dropped before any run; ``"dequeue"``: a queued run
    skipped). *refusal* gives the figures, sandbox use included, never its
    text, which is for logs and run errors. *payer_told*: whose own quota it is
    (``agent_carriers.unattended_payer``: the agent's owner, or its carrier);
    :func:`notify_owner_quota_level` tells them once per window, so they are
    left out here. Never raises.
    """
    agent_id = getattr(agent, "id", None)
    if agent_id is None or not await _first_of_the_day(agent_id, now):
        return False
    try:
        from app.core.database import async_session
        from app.services.notify import notify_web_user

        agent_name = getattr(agent, "name", None) or str(agent_id)
        assignment_name = getattr(assignment, "name", None) or str(getattr(assignment, "id", ""))
        owner_id = getattr(agent, "user_id", None)
        what = (
            "deliveries are dropped without a run"
            if where == "delivery"
            else "queued runs are skipped before they start"
        )
        title = f"Agent '{agent_name}' has spent its agentic quota: assignment '{assignment_name}' stopped running"
        if payer_told is not None:
            whose = "owner" if str(payer_told) == str(owner_id) else "person charged for the quota"
            title = (
                f"The {whose} of agent '{agent_name}' has spent their agentic quota: assignment "
                f"'{assignment_name}' stopped running"
            )
        summary = (
            f"Quota spent: {_used_of(refusal.current, refusal.limit, refusal.period)}. "
            f"Until the quota resets, its {what}. Raise the quota in Settings, or cancel the "
            "waiting runs from Operations. This notice is sent once a day per agent."
        )
        async with async_session() as db:
            admins = await _admin_ids(db)
            recipients = [user_id for user_id in _recipients(owner_id, admins) if user_id != str(payer_told)]
            for user_id in recipients:
                await notify_web_user(
                    db,
                    user_id,
                    title=title,
                    summary=summary,
                    source_label=SOURCE_LABEL,
                    extra_data={
                        "notification_source": NOTIFICATION_SOURCE,
                        "agent_id": str(agent_id),
                        "assignment_id": str(getattr(assignment, "id", "")),
                        "where": where,
                        "path": f"/agents/{agent_id}",
                    },
                )
            await db.commit()
        logger.warning(
            "Agent %s (%s) crossed its agentic quota on assignment '%s' (%s); notified %d user(s).",
            agent_name,
            agent_id,
            assignment_name,
            where,
            len(recipients),
        )
        return True
    except Exception as exc:
        logger.warning(
            "Quota exhausted notice for agent %s could not be sent: %s", agent_id, format_exception_message(exc)
        )
        return False
