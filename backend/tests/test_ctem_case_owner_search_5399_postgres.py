# SPDX-License-Identifier: Apache-2.0
"""``find_ctem_case_owner``'s search and the owner kind check on a real database (#5399).

The search answers the platform groups by name and the active people by name or email: the reach
of the case page's owner picker, which a non-admin operator reads too. The kind check names a
group id passed as a person, and a user id passed as a team.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.models.group import Group
from app.models.user import User
from app.services.builtin_tools.ctem_cases import (find_case_owners,
                                                   owner_kind_error)
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemcaseowners", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _user(name: str, *, active: bool = True, role: str = "user") -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{name.lower().replace(' ', '.')}-{uuid.uuid4().hex[:6]}@test.local",
        full_name=name,
        hashed_password="x",
        role=role,
        is_active=active,
    )


async def test_a_team_and_the_active_people_are_found_by_name() -> None:
    async with _database() as sessions, sessions() as db:
        team = Group(id=uuid.uuid4(), name="Platform Team")
        other = Group(id=uuid.uuid4(), name="Finance")
        anna, gone = _user("Anna Platform"), _user("Platform Leaver", active=False)
        db.add_all([team, other, anna, gone])
        await db.commit()

        found = await find_case_owners(db, "  PLATFORM ")
    assert found["groups"] == [{"owner_group_id": str(team.id), "name": "Platform Team"}]
    assert [p["owner_user_id"] for p in found["people"]] == [str(anna.id)]


async def test_a_like_wildcard_in_the_query_is_matched_literally() -> None:
    async with _database() as sessions, sessions() as db:
        db.add_all([Group(id=uuid.uuid4(), name="Ops 100%"), Group(id=uuid.uuid4(), name="Ops 1000")])
        await db.commit()
        found = await find_case_owners(db, "100%")
    assert [t["name"] for t in found["groups"]] == ["Ops 100%"]


async def test_the_kind_check_names_a_team_passed_as_a_person_and_the_reverse() -> None:
    async with _database() as sessions, sessions() as db:
        team, person = Group(id=uuid.uuid4(), name="Platform Team"), _user("Bob")
        db.add_all([team, person])
        await db.commit()

        assert await owner_kind_error(db, team.id, None) == f"{team.id} is a team: pass it as owner_group_id"
        assert await owner_kind_error(db, None, person.id) == f"{person.id} is a person: pass it as owner_user_id"
        assert await owner_kind_error(db, person.id, None) is None
        assert await owner_kind_error(db, None, team.id) is None
        assert await owner_kind_error(db, uuid.uuid4(), uuid.uuid4()) is None
