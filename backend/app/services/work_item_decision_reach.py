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

"""Whether a decision gate's recipient is likely to see it (#2390).

A ``needs_human`` work item is valid when its recipient is an active account,
whether or not a person ever signs in to it: a gate addressed to the seed
account, or to a person who left, can wait for days. Two read-only signals,
neither of which refuses a write nor notifies anyone:

* **At the write.** :func:`inactive_reason` reads the recipient's last
  sign-in (its newest ``login`` audit row): never, or not for
  ``work_item_recipient_inactive_days`` days, or the technical seed account
  (``settings.admin_email``), or a group none of whose members signed in in
  that window. The tool answer of create / update / get carries it as a
  warning line (:func:`app.services.work_item_recipient.recipient_line`).
* **Fleet health.** The ``decision_recipient_inactive`` finding
  (``services/fleet_health_signals.py``), read live.

The decision card a gate raises once at filing is the only notification a
decision produces: no reminder (unseen, past due, administrators' summary) is
ever sent about a decision already waiting (#5292).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.core.utils import safe_uuid


def inactive_days() -> int:
    from app.core.config import settings

    return max(int(getattr(settings, "work_item_recipient_inactive_days", 7) or 7), 1)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ── Pure rules ───────────────────────────────────────────────────────────────


def signed_in_recently(last_login: datetime | None, *, now: datetime, days: int) -> bool:
    """Whether *last_login* falls within the last *days* days."""
    last = _aware(last_login)
    return last is not None and last >= now - timedelta(days=days)


def person_inactive_reason(
    *,
    email: str | None,
    last_login: datetime | None,
    now: datetime,
    days: int,
    seed_email: str | None,
    active: bool = True,
) -> str | None:
    """Why a person-recipient is unlikely to see a gate, or ``None``."""
    if not active:
        return "the recipient's account is deactivated"
    if seed_email and email and email.strip().lower() == seed_email.strip().lower():
        return "the recipient is the platform's technical seed account, which no person signs in to"
    if last_login is None:
        return "the recipient has never signed in"
    if not signed_in_recently(last_login, now=now, days=days):
        return f"the recipient last signed in on {_aware(last_login).date().isoformat()}, over {days} days ago"  # type: ignore[union-attr]
    return None


def group_inactive_reason(member_logins: Sequence[datetime | None], *, now: datetime, days: int) -> str | None:
    """Why a group-recipient is unlikely to see a gate (no member signed in recently), or ``None``."""
    if any(signed_in_recently(at, now=now, days=days) for at in member_logins):
        return None
    if not member_logins:
        return "its recipient groups have no member"
    return f"no member of its recipient groups signed in within {days} days"



# ── Reads ────────────────────────────────────────────────────────────────────


async def last_logins(db: Any, user_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, datetime]:
    """The last sign-in of each account: its newest ``login`` audit row."""
    from sqlalchemy import func

    from app.models.audit_log import AuditLog

    ids = list({u for u in user_ids if u is not None})
    if not ids:
        return {}
    rows = await db.execute(
        select(AuditLog.user_id, func.max(AuditLog.created_at))
        .where(AuditLog.action == "login", AuditLog.user_id.in_(ids))
        .group_by(AuditLog.user_id)
    )
    return {uid: at for uid, at in rows.all()}


async def inactive_reasons(
    db: Any, recipients: Sequence[tuple[Any, Any]], *, now: datetime | None = None
) -> list[str | None]:
    """For each ``(person id, group ids)`` recipient, why it is unlikely to see a gate, or ``None``.

    ``(None, None)`` (the administrators) is never inactive. Three queries for the whole batch.
    """
    from app.core.config import settings
    from app.models.group import GroupMember
    from app.models.user import User

    now = now or datetime.now(UTC)
    days = inactive_days()
    people = {u for person, _ in recipients if (u := safe_uuid(str(person)) if person else None) is not None}
    groups = {g for _, gids in recipients for g in (safe_uuid(str(x)) for x in (gids or [])) if g is not None}
    members: dict[uuid.UUID, list[uuid.UUID]] = {}
    if groups:
        for gid, uid in (
            await db.execute(select(GroupMember.group_id, GroupMember.user_id).where(GroupMember.group_id.in_(groups)))
        ).all():
            members.setdefault(gid, []).append(uid)
    emails: dict[uuid.UUID, str | None] = {}
    active: dict[uuid.UUID, bool] = {}
    if people:
        for uid, email, is_active in (
            await db.execute(select(User.id, User.email, User.is_active).where(User.id.in_(people)))
        ).all():
            emails[uid], active[uid] = email, bool(is_active)
    logins = await last_logins(db, {*people, *(u for us in members.values() for u in us)})
    out: list[str | None] = []
    for person, gids in recipients:
        if gids:
            ids = [g for g in (safe_uuid(str(x)) for x in gids) if g is not None]
            out.append(
                group_inactive_reason([logins.get(u) for g in ids for u in members.get(g, [])], now=now, days=days)
            )
            continue
        uid = safe_uuid(str(person)) if person else None
        if uid is None:
            out.append(None)
            continue
        if uid not in emails:
            out.append("the recipient is no longer on the platform")
            continue
        out.append(
            person_inactive_reason(
                email=emails.get(uid),
                last_login=logins.get(uid),
                now=now,
                days=days,
                seed_email=settings.admin_email,
                active=active.get(uid, True),
            )
        )
    return out


async def inactive_reason(db: Any, *, user_id: Any, group_ids: Any, now: datetime | None = None) -> str | None:
    """Why the recipient of one gate is unlikely to see it, or ``None``."""
    return (await inactive_reasons(db, [(user_id, group_ids)], now=now))[0]


def warning_line(reason: str) -> str:
    """The tool line a write answers with when its recipient is unlikely to see the gate."""
    return (
        f"  - warning: {reason}, so this decision may wait unseen; name an active person with "
        "recipient (a user id, an email, or group: followed by a group id)."
    )


# ── Administrators ───────────────────────────────────────────────────────────


async def _admin_ids(db: Any) -> list[str]:
    from app.models.user import User

    rows = await db.execute(select(User.id).where(User.role == "admin", User.is_active.is_(True)))
    return [str(a) for a in rows.scalars().all()]


__all__ = [
    "group_inactive_reason",
    "inactive_reason",
    "inactive_reasons",
    "person_inactive_reason",
    "signed_in_recently",
    "warning_line",
]
