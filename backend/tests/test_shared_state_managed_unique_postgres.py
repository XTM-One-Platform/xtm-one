"""One company-managed shared-state entry per owner agent and key, whoever created it (#2938).

The only unique index on unfiled rows was ``(user_id, key)``: two runs of one
company-managed agent acting for different people (or for none, NULLs being
distinct) each committed their own company-managed row under one key, and the
key lookup (``LIMIT 1``) reached one of them only. Against a real PostgreSQL:
concurrent creates from three user contexts end on one row holding every
write, personal rows of two people stay two, and the migration settles the
duplicates an older build left without losing a value key or a note.
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import uuid
from datetime import timedelta
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - every table, for ALL_TABLES
from app.models.agent import Agent
from app.models.shared_state import SharedState
from app.models.user import User
from app.services import shared_state as shared_state_service
from app.services.company_managed_writes import agent_writer
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_MIGRATION = next((pathlib.Path(__file__).resolve().parents[1] / "alembic/versions").glob("s2938ssmanaged1_*.py"))


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location(_MIGRATION.stem, _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _seed(sessions: async_sessionmaker[AsyncSession]) -> tuple[User, User, Agent]:
    async with sessions() as db:
        alice, bob = (
            User(
                id=uuid.uuid4(),
                email=f"{name}-{uuid.uuid4().hex[:8]}@test.local",
                full_name=name,
                hashed_password="x",
            )
            for name in ("alice", "bob")
        )
        db.add_all([alice, bob])
        await db.flush()
        agent = Agent(
            id=uuid.uuid4(),
            user_id=alice.id,
            name="Fleet agent",
            slug=f"fleet-{uuid.uuid4().hex[:6]}",
            is_company_managed=True,
            builtin_tool_ids=["shared_state"],
        )
        db.add(agent)
        await db.commit()
        return alice, bob, agent


@pytest.mark.asyncio
async def test_concurrent_creates_from_three_user_contexts_end_on_one_row() -> None:
    async with scratch_database("ssmanaged", tables=ALL_TABLES, extensions=("vector",)) as db:
        alice, bob, agent = await _seed(db.sessions)
        writer = agent_writer(is_company_managed=True, agent_id=agent.id)

        async def _write(user_id: str | None, path: str) -> dict[str, Any]:
            return await shared_state_service.upsert_state(
                user_id=user_id,
                key="fleet:counters",
                value={path: 1},
                acting_agent_id=str(agent.id),
                is_company_managed=True,
                writer=writer,
            )

        await asyncio.gather(
            _write(str(alice.id), "refresh"),
            _write(str(bob.id), "board_report"),
            _write(None, "anonymous"),
        )

        async with db.sessions() as session:
            rows = (
                (await session.execute(select(SharedState).where(SharedState.key == "fleet:counters"))).scalars().all()
            )
        assert len(rows) == 1
        assert rows[0].is_company_managed is True
        assert rows[0].value == {"refresh": 1, "board_report": 1, "anonymous": 1}


@pytest.mark.asyncio
async def test_personal_rows_of_two_people_under_one_key_stay_two() -> None:
    async with scratch_database("ssmanaged", tables=ALL_TABLES, extensions=("vector",)) as db:
        alice, bob, _ = await _seed(db.sessions)
        personal = agent_writer(is_company_managed=False, agent_id=uuid.uuid4())
        for user in (alice, bob):
            await shared_state_service.upsert_state(
                user_id=str(user.id), key="todo", value={"who": user.full_name}, writer=personal
            )
        async with db.sessions() as session:
            rows = (await session.execute(select(SharedState).where(SharedState.key == "todo"))).scalars().all()
        assert sorted(r.value["who"] for r in rows) == ["alice", "bob"]


@pytest.mark.asyncio
async def test_the_migration_merges_duplicates_and_keeps_the_others_resolved() -> None:
    migration = _load_migration()
    async with scratch_database("ssmanaged", tables=ALL_TABLES, extensions=("vector",)) as db:
        alice, bob, agent = await _seed(db.sessions)
        engine = db.sessions.kw["bind"]
        # What an older build left: two company-managed rows of one owner agent
        # under one key. The index this revision builds has to go first.
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f"DROP INDEX {migration.INDEX}")
        older, newer = uuid.uuid4(), uuid.uuid4()
        async with db.sessions() as session:
            session.add_all(
                [
                    SharedState(
                        id=older,
                        user_id=alice.id,
                        is_company_managed=True,
                        owner_agent_id=agent.id,
                        key="fleet:counters",
                        value={"refresh": {"n": 1}, "shared": "old"},
                        notes=[{"at": "2026-11-01T00:00:00+00:00", "agent_id": None, "note": "older"}],
                    ),
                    SharedState(
                        id=newer,
                        user_id=bob.id,
                        is_company_managed=True,
                        owner_agent_id=agent.id,
                        key="fleet:counters",
                        value={"board_report": "x", "shared": "new"},
                        notes=[{"at": "2026-11-02T00:00:00+00:00", "agent_id": None, "note": "newer"}],
                    ),
                    # Another fleet's entry under the same key is not a duplicate.
                    SharedState(
                        user_id=None,
                        is_company_managed=True,
                        owner_agent_id=None,
                        key="fleet:counters",
                        value={"other": True},
                    ),
                ]
            )
            await session.commit()
            await session.execute(
                update(SharedState)
                .where(SharedState.id == newer)
                .values(updated_at=SharedState.updated_at + timedelta(hours=1))
            )
            await session.commit()

        async with engine.connect() as conn:
            moved = await conn.run_sync(migration.merge_duplicates)
            await conn.commit()
        assert moved == 1

        async with db.sessions() as session:
            kept = await session.get(SharedState, newer)
            archived = await session.get(SharedState, older)
        assert kept is not None and archived is not None
        assert kept.key == "fleet:counters" and kept.status == "active"
        assert kept.value == {"board_report": "x", "shared": "new", "refresh": {"n": 1}}
        assert [n["note"] for n in kept.notes][:2] == ["older", "newer"]
        assert str(older) in kept.notes[-1]["note"]
        assert archived.key == f"fleet:counters#dup-{str(older)[:8]}"
        assert archived.status == "resolved" and archived.resolved_at is not None
        assert archived.value == {"refresh": {"n": 1}, "shared": "old"}
        assert str(newer) in archived.notes[-1]["note"]

        # The index now builds, and a second pass has nothing left to merge.
        async with engine.begin() as conn:
            await conn.exec_driver_sql(
                f"CREATE UNIQUE INDEX {migration.INDEX} ON shared_states (owner_agent_id, key) "
                "WHERE workspace_id IS NULL AND is_company_managed IS TRUE"
            )
            assert await conn.run_sync(migration.merge_duplicates) == 0


def test_the_archived_key_stays_within_the_key_length() -> None:
    migration = _load_migration()
    row_id = str(uuid.uuid4())
    key = migration.archived_key("k" * 200, row_id)
    assert len(key) == 200 and key.endswith(f"#dup-{row_id[:8]}")
    assert migration.merge_values({"a": 1}, [{"a": 2, "b": 3}, None, {"b": 4}]) == {"a": 1, "b": 3}
