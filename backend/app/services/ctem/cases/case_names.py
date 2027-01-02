# SPDX-License-Identifier: Apache-2.0

"""The names of the people, teams and agents a case page shows, read in one statement (#6303).

The audit trail, the gate records and the other decisions each read the same names, up to ten statements of one open.
An agent the viewer could not open elsewhere stays unnamed (``caller_visible_filter``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import String, cast, literal, null, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.group import Group
from app.models.user import User


@dataclass
class Refs:
    """The ids a page names, as they are written: one that is no id is never looked up."""

    users: set[str] = field(default_factory=set)
    groups: set[str] = field(default_factory=set)
    agents: set[str] = field(default_factory=set)

    def add(self, other: Refs) -> Refs:
        """These ids and those of *other*."""
        return Refs(self.users | other.users, self.groups | other.groups, self.agents | other.agents)


@dataclass
class Names:
    """The names found, by id."""

    people: dict[str, str] = field(default_factory=dict)
    emails: dict[str, str] = field(default_factory=dict)
    teams: dict[str, str] = field(default_factory=dict)
    agents: dict[str, str] = field(default_factory=dict)


def _ids(values: Iterable[str]) -> list[uuid.UUID]:
    out: set[uuid.UUID] = set()
    for value in values:
        try:
            out.add(uuid.UUID(str(value)))
        except ValueError:
            continue
    return sorted(out)


async def read(db: AsyncSession, refs: Refs, *, viewer_id: uuid.UUID, group_ids: list[str]) -> Names:
    """The names of *refs* as the viewer *viewer_id*, member of *group_ids*, may read them."""
    from app.api.v1.helpers import caller_visible_filter

    parts = []
    if users := _ids(refs.users):
        parts.append(select(literal("user"), User.id, User.full_name, User.email).where(User.id.in_(users)))
    if teams := _ids(refs.groups):
        parts.append(select(literal("team"), Group.id, Group.name, cast(null(), String)).where(Group.id.in_(teams)))
    if agents := _ids(refs.agents):
        readable = caller_visible_filter(Agent, viewer_id, group_ids)
        parts.append(
            select(literal("agent"), Agent.id, Agent.name, cast(null(), String)).where(Agent.id.in_(agents), readable)
        )
    found = Names()
    if not parts:
        return found
    for kind, ident, name, email in (await db.execute(union_all(*parts))).all():
        if kind == "user":
            found.people[str(ident)] = name
            found.emails[str(ident)] = email
        else:
            (found.teams if kind == "team" else found.agents)[str(ident)] = name
    return found
