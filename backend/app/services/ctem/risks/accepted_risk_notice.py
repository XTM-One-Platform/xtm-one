# SPDX-License-Identifier: Apache-2.0

"""#6744: tell the person who accepted a risk before it ends.

One notice per person, in the notification bell, never one per accepted risk. It goes out when the first of theirs has
:data:`TOLD_DAYS` left and names all those that end within :data:`GATHERED_DAYS`, so a person hears of it every two
weeks at most. The person is who accepted the risk, else its owner, else the first active person of the team that owns
it. What was told is read back from the notices sent, with the end date each named: a risk given a later date is told
again before that one.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_accepted_risk import CtemAcceptedRisk

logger = logging.getLogger(__name__)

TOLD_DAYS = 14
#: One of the choices of the page's "Ends" filter, so the notice opens the list on what it names.
GATHERED_DAYS = 30
SOURCE_LABEL = "Accepted risks"
PAGE_PATH = "/ctem/cases/accepted-risks"
INTERVAL_SECONDS = 3600
LEASE_KEY = "ctem:accepted-risks:notice-lease"


@dataclass
class _Told:
    """What one person is told of, and the filter of the page that lists it."""

    rows: list[CtemAcceptedRisk] = field(default_factory=list)
    filters: set[str] = field(default_factory=set)


async def tell_if_due(db: AsyncSession, *, now: datetime) -> int:
    """Run :func:`tell_before_the_end` at most once per :data:`INTERVAL_SECONDS`; the notices written."""
    from app.core.redis import redis_client

    try:
        client = await redis_client()
        if not await client.set(LEASE_KEY, "1", nx=True, ex=INTERVAL_SECONDS):
            return 0
    except Exception as exc:
        logger.debug("Accepted risk notice lease not taken: %s", format_exception_message(exc))
        return 0
    return await tell_before_the_end(db, now=now)


async def tell_before_the_end(db: AsyncSession, *, now: datetime) -> int:
    """Write the notices that are due; how many. The caller commits."""
    from app.services.notify import notify_web_user

    risk = CtemAcceptedRisk
    query = select(risk).where(
        risk.ended_at.is_(None), risk.expires_at > now, risk.expires_at <= now + timedelta(days=GATHERED_DAYS)
    )
    rows = list((await db.execute(query.order_by(risk.expires_at, risk.id))).scalars())
    if not rows:
        return 0
    known = await _already_told(db, now)
    people: dict[uuid.UUID, _Told] = {}
    for row in rows:
        if known.get(str(row.id)) != _end(row) and (told := await _person_of(db, row)) is not None:
            person, listed = told
            people.setdefault(person, _Told()).rows.append(row)
            people[person].filters.add(listed)
    sent = 0
    for person, told_of in people.items():
        first, last = told_of.rows[0], told_of.rows[-1]
        if first.expires_at is None or last.expires_at is None or first.expires_at > now + timedelta(days=TOLD_DAYS):
            continue
        count = len(told_of.rows)
        title = (
            f"{count} accepted risks end by {last.expires_at.date().isoformat()}"
            if count > 1
            else f"The accepted risk '{first.title}' ends on {first.expires_at.date().isoformat()}"
        )
        only = f"&ar_f_{next(iter(told_of.filters))}" if len(told_of.filters) == 1 else ""
        opens = f"{PAGE_PATH}?ar_f_ends={GATHERED_DAYS}{only}"
        await notify_web_user(
            db,
            str(person),
            title=title,
            summary=_what_happens(told_of.rows),
            source_label=SOURCE_LABEL,
            extra_data={
                "notification_source": "ctem_accepted_risks",
                "path": opens,
                "accepted_risks": {str(row.id): _end(row) for row in told_of.rows},
            },
        )
        sent += 1
    return sent


def _what_happens(rows: Sequence[CtemAcceptedRisk]) -> str:
    """What the end of *rows* does: a case reopens only for a risk accepted on one (pure)."""
    on_cases = sum(row.case_id is not None for row in rows)
    if len(rows) > 1:
        reopens = "their cases reopen as New and " if on_cases else ""
        return f"On its end date each stops applying: {reopens}the signals held are judged again. Extend or end them."
    reopens = "its case reopens as New and " if on_cases else ""
    return f"On that day {reopens}the signals it holds are judged again. Extend it, end it now, or let it end."


def _end(row: CtemAcceptedRisk) -> str:
    return row.expires_at.isoformat() if row.expires_at else ""


async def _already_told(db: AsyncSession, now: datetime) -> dict[str, str]:
    """The end date each accepted risk was last told of."""
    from app.models.activity import Activity

    query = select(Activity.extra_data).where(
        Activity.activity_type == "notification",
        Activity.agent_name == SOURCE_LABEL,
        # A risk told of ends within the days gathered, so an older notice says nothing of one still in force.
        Activity.created_at >= now - timedelta(days=GATHERED_DAYS + 1),
    )
    out: dict[str, str] = {}
    for extra in (await db.execute(query.order_by(Activity.created_at))).scalars():
        named: Any = (extra or {}).get("accepted_risks")
        if isinstance(named, Mapping):
            out |= {str(key): str(value) for key, value in named.items()}
    return out


async def _person_of(db: AsyncSession, row: CtemAcceptedRisk) -> tuple[uuid.UUID, str] | None:
    """Who is told of *row*, with the page's filter that lists it for them; ``None`` when nobody can read it."""
    from app.models.user import User
    from app.services.ctem.core import access as ctem_access
    from app.services.ctem.risks.team_members import team_member_ids

    owner = f"owner={row.owner_user_id or row.owner_group_id}"
    wanted = [(row.accepted_by_user_id, f"accepted_by={row.accepted_by_user_id}"), (row.owner_user_id, owner)]
    if row.owner_group_id is not None:
        wanted += [(member, owner) for member in await team_member_ids(db, row.owner_group_id)]
    for person, listed in wanted:
        user = await db.get(User, person) if person is not None else None
        if user is not None and user.is_active and await ctem_access.level(db, user) is not None:
            return user.id, listed
    return None
