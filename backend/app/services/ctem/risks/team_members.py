# SPDX-License-Identifier: Apache-2.0

"""The people of a team."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def team_people(db: AsyncSession, where: Any) -> list[tuple[Any, Any, Any]]:
    """``(group id, group name, user id)`` of the active managers, then the active members, of the groups *where* selects.

    The people who act for a team owner (#5271): its managers first, then its members, each by
    account creation then id.
    """
    from app.models.group import Group, GroupManager, GroupMember
    from app.models.user import User

    order = (User.created_at.asc(), User.id.asc())
    rows: list[tuple[Any, Any, Any]] = []
    for link in (GroupManager, GroupMember):
        result = await db.execute(
            select(Group.id, Group.name, User.id)
            .join(link, link.group_id == Group.id)
            .join(User, User.id == link.user_id)
            .where(where, User.is_active.is_(True))
            .order_by(*order)
        )
        rows.extend(tuple(r) for r in result.all())
    return rows


async def team_member_ids(db: AsyncSession, group_id: uuid.UUID) -> list[uuid.UUID]:
    """The active managers, then the active members, of *group_id*, each once (#5271): who acts for a team owner."""
    from app.models.group import Group

    return list(dict.fromkeys(row[2] for row in await team_people(db, Group.id == group_id)))
