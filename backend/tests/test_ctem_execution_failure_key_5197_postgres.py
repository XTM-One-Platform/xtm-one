"""An injector fault is keyed by injector and case (#5197), through create_work_item on PostgreSQL.

Keyed by injector alone, a second case's fault on the same injector was deduplicated into the first
case's item as a note: the second case had no card and no link. ``create_work_item`` now writes the
payload's case into the key, and an item filed before under the injector alone still takes a
recurrence of its own case, never another case's fault. ``integration``: CI's integration job is
the one with a PostgreSQL service.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import update

import app.models  # noqa: F401 - every table, for ALL_TABLES
from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import work_item as wi_service
from app.services.company_managed_writes import person_writer
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

pytestmark = pytest.mark.integration

WRITER = person_writer(is_admin=False)
LEGACY = f"{EXECUTION_FAILURE_PREFIX}injector-nmap"
CASE_A = "5d8f3c2a-1b4e-4a6f-9c7d-2e1f0a9b8c7d"
CASE_B = "7a1e2b3c-4d5e-4f60-8a9b-0c1d2e3f4a5b"


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    async with scratch_database("wifault", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _member(sessions: Any) -> User:
    user = User(id=uuid.uuid4(), email=f"m-{uuid.uuid4().hex[:8]}@test.local", full_name="M", hashed_password="x")
    async with sessions() as db:
        db.add(user)
        await db.commit()
    await add_owner(sessions, user.id)
    return user


async def _fault(user: User, case: str | None, title: str = "Injector fault on injector-nmap") -> dict[str, Any]:
    payload = {"case_id": case, "ctem_case_id": case, "simulation_id": "sim-1"} if case else {}
    return await wi_service.create_work_item(
        user_id=str(user.id),
        title=title,
        writer=WRITER,
        owner_agent_id=owner_of(user.id),
        correlation_key=LEGACY,
        payload=payload,
        dedupe=True,
        dedupe_by="key",
    )


async def test_two_cases_one_injector_file_two_items_and_a_recurrence_is_a_note() -> None:
    async with _database() as sessions:
        user = await _member(sessions)
        first = await _fault(user, CASE_A)
        assert first["correlation_key"] == f"{LEGACY}:{CASE_A}"
        second = await _fault(user, CASE_B, title="Another fault on injector-nmap")
        assert second["id"] != first["id"] and "deduplicated" not in second
        assert second["correlation_key"] == f"{LEGACY}:{CASE_B}"
        again = await _fault(user, CASE_A, title="The same fault again")
        assert again["id"] == first["id"] and again["deduplicated"] is True


async def test_an_item_of_the_former_key_takes_a_recurrence_of_its_own_case_only() -> None:
    async with _database() as sessions:
        user = await _member(sessions)
        legacy = await _fault(user, None)
        assert legacy["correlation_key"] == LEGACY
        # The item a deployment filed before #5197: the injector alone in the key, the case in the payload.
        async with sessions() as db:
            await db.execute(
                update(WorkItem)
                .where(WorkItem.id == uuid.UUID(legacy["id"]))
                .values(payload={"case_id": CASE_A, "ctem_case_id": CASE_A})
            )
            await db.commit()
        same = await _fault(user, CASE_A, title="The same fault again")
        assert same["id"] == legacy["id"] and same["deduplicated"] is True
        other = await _fault(user, CASE_B, title="A fault of another case")
        assert other["id"] != legacy["id"] and "deduplicated" not in other
        assert other["correlation_key"] == f"{LEGACY}:{CASE_B}"
