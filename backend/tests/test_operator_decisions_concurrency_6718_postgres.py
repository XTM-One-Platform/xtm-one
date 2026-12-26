# SPDX-License-Identifier: Apache-2.0
"""Concurrent writers of a learned skill each keep their text (#6718), on PostgreSQL.

``record_lesson`` used to read the skill, build the new body, then lock: two runs on one
version both answered ``changed`` and the live skill kept only the second decision.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import urllib.parse
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 - registers every mapper
from app.core.database import Base
from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.skill_version import SkillVersion
from app.models.user import User
from app.services import builtin_learned_skill as learned

pytestmark = pytest.mark.integration


def _base_url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql+asyncpg://copilot:copilot@localhost:5432/copilot")


@asynccontextmanager
async def _temp_database() -> AsyncIterator[async_sessionmaker]:
    from app.core import database as db_module

    parsed = urllib.parse.urlparse(_base_url())
    admin_url = parsed._replace(path="/postgres").geturl()
    db_name = f"opdec_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    except (DBAPIError, OperationalError, ProgrammingError) as exc:
        orig = getattr(exc, "orig", None)
        if (getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)) == "42501":
            pytest.skip("DATABASE_URL user requires CREATEDB privilege")
        raise
    except Exception as exc:  # pragma: no cover - no PG in this environment
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    finally:
        await admin_engine.dispose()
    engine = create_async_engine(parsed._replace(path=f"/{db_name}").geturl(), pool_size=20)
    original = db_module.async_session
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        db_module.async_session = sessions
        yield sessions
    finally:
        db_module.async_session = original
        await engine.dispose()
        cleanup = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with cleanup.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        finally:
            await cleanup.dispose()


async def _seed(sessions, *, agents: int = 2) -> list[uuid.UUID]:
    """An administrator and *agents* seeded CTEM agents."""
    async with sessions() as db:
        admin = User(
            id=uuid.uuid4(), email="admin@example.com", full_name="Admin", hashed_password="x", role="platform_admin"
        )
        db.add(admin)
        await db.flush()
        rows = [
            Agent(
                user_id=admin.id,
                name=f"CTEM agent {i}",
                slug=f"ctem-agent-{i}",
                persona="p",
                is_builtin=True,
                is_company_managed=True,
                tags=["ctem"],
            )
            for i in range(agents)
        ]
        db.add_all(rows)
        await db.commit()
        return [row.id for row in rows]


def _tool(agent_id: uuid.UUID):
    from app.services.builtin_tools import build_learned_lesson_tool

    _, executor = build_learned_lesson_tool(agent_id=str(agent_id), user_id=None, run_id="r")
    return executor._handlers["record_learned_lesson"]


async def _skills(sessions, tag: str) -> list[AgentSkill]:
    async with sessions() as db:
        rows = (await db.execute(select(AgentSkill))).scalars().all()
        return [row for row in rows if tag in (row.tags or [])]


def _hold_after_first_read(monkeypatch, name: str, resume: asyncio.Event) -> asyncio.Event:
    """The first caller of ``learned.<name>`` keeps the row it read and waits; answers when it has read."""
    real = getattr(learned, name)
    has_read = asyncio.Event()

    async def _read_then_wait(db, *args, **kwargs):
        row = await real(db, *args, **kwargs)
        if not has_read.is_set():
            has_read.set()
            await asyncio.wait_for(resume.wait(), 10)
        return row

    monkeypatch.setattr(learned, name, _read_then_wait)
    return has_read


@pytest.mark.parametrize("scope", ["agent", "organization"])
async def test_an_administrators_save_between_the_read_and_the_write_is_kept(monkeypatch, scope) -> None:
    async with _temp_database() as sessions:
        agent_id, *_ = await _seed(sessions)
        record = _tool(agent_id)
        assert json.loads(await record(title="First", text="first rule", scope=scope))["changed"] is True
        tag = learned.OPERATOR_DECISIONS_TAG if scope == "organization" else learned.agent_tag(agent_id)
        ensure = "ensure_operator_decisions_skill" if scope == "organization" else "ensure_learned_skill"
        resume = asyncio.Event()
        has_read = _hold_after_first_read(monkeypatch, ensure, resume)
        writing = asyncio.create_task(record(title="Second", text="second rule", scope=scope))
        await asyncio.wait_for(has_read.wait(), 10)
        async with sessions() as db:
            skill = await db.get(AgentSkill, (await _skills(sessions, tag))[0].id)
            skill.content = skill.content.replace("first rule", "first rule, with the administrator's detail")
            await db.commit()
        resume.set()
        assert json.loads(await writing)["changed"] is True
        (skill,) = await _skills(sessions, tag)
        assert "first rule, with the administrator's detail" in skill.content
        assert "## Second\nsecond rule" in skill.content


async def test_two_runs_writing_at_once_both_keep_their_decision() -> None:
    async with _temp_database() as sessions:
        agent_ids = await _seed(sessions, agents=8)
        await _tool(agent_ids[0])(title="Seed", text="s", scope="organization")
        answers = await asyncio.gather(
            *(_tool(a)(title=f"Decision {i}", text=f"rule {i}", scope="organization") for i, a in enumerate(agent_ids))
        )
        assert all(json.loads(answer)["changed"] is True for answer in answers), answers
        (skill,) = await _skills(sessions, learned.OPERATOR_DECISIONS_TAG)
        assert all(f"## Decision {i}\nrule {i}\n" in skill.content for i in range(len(agent_ids)))
        async with sessions() as db:
            query = select(SkillVersion).where(SkillVersion.skill_id == skill.id).order_by(SkillVersion.version_number)
            versions = (await db.execute(query)).scalars().all()
        # Every version holds everything the one before it held.
        assert versions[-1].content == skill.content
        for before, after in itertools.pairwise(versions):
            assert before.content.rstrip() in after.content


async def test_the_first_two_decisions_written_at_once_share_one_skill() -> None:
    async with _temp_database() as sessions:
        agent_ids = await _seed(sessions, agents=4)
        answers = await asyncio.gather(
            *(_tool(a)(title=f"Decision {i}", text=f"rule {i}", scope="organization") for i, a in enumerate(agent_ids))
        )
        assert all(json.loads(answer)["changed"] is True for answer in answers), answers
        (skill,) = await _skills(sessions, learned.OPERATOR_DECISIONS_TAG)
        assert all(f"rule {i}" in skill.content for i in range(len(agent_ids)))
