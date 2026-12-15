"""Every skill writer leaves a version that holds the skill, on PostgreSQL.

An evaluation run pins the newest version of each skill and runs that body;
chat runs the live skill. So after any write, through the writer's public path,
the newest version must hold the skill's content, description and
compatibility: the scheduled URL refresh, the built-in seed, the agent import,
the catalog install, the agent builder and the package import. A package
re-import appends and never renumbers, so a pinned number keeps its content.
The migration gives version 1 to the skills written before, once.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app.models  # noqa: F401 - registers every table on Base.metadata
import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.agents.seed import seed_builtin_skills
from app.api.v1.agent_import import create_agent_from_bundle
from app.api.v1.agent_skills import export_skill, import_skill_package
from app.api.v1.public_catalog import add_catalog_item_to_account
from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.skill_version import SkillVersion
from app.models.user import User
from app.services.autonomous import _refresh_stale_skills
from app.services.builtin_tools import build_agent_builder_tool
from app.services.skill_package_manager import (SkillPackageVersion,
                                                build_skill_package_zip)
from app.services.skill_versioning import version_skill_if_changed
from app.tools.base import ToolCall
from fastapi import Response
from sqlalchemy import select
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "a3270skver01_backfill_skill_versions.py"


def _load_revision():
    spec = importlib.util.spec_from_file_location("a3270skver01", _REVISION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@asynccontextmanager
async def _database(prefix: str):
    async with scratch_database(prefix, tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True) as db:
        yield db


async def _user(session, *, admin: bool = False) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"skillver-{uuid.uuid4().hex[:8]}@example.com",
        full_name="Skill Writer",
        hashed_password="x",
        role="admin" if admin else "user",
    )
    session.add(user)
    await session.flush()
    return user


async def _versions(session, skill_id) -> list[SkillVersion]:
    rows = await session.execute(
        select(SkillVersion).where(SkillVersion.skill_id == skill_id).order_by(SkillVersion.version_number)
    )
    return list(rows.scalars().all())


async def _assert_head_holds_skill(session, skill_id) -> list[SkillVersion]:
    skill = (await session.execute(select(AgentSkill).where(AgentSkill.id == skill_id))).scalar_one()
    versions = await _versions(session, skill_id)
    assert versions, f"skill {skill.name!r} has no version"
    head = versions[-1]
    assert (head.content, head.description, head.compatibility) == (
        skill.content,
        skill.description,
        skill.compatibility,
    )
    return versions


def _skill_md(name: str, description: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n{body}\n"


class _FakeAsyncClient:
    def __init__(self, body: str):
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    async def get(self, url, headers=None):
        return httpx.Response(200, text=self._body, request=httpx.Request("GET", url))


async def test_the_scheduled_refresh_versions_the_body_it_fetched():
    async with _database("skillver_refresh") as db:
        async with db.sessions() as session:
            user = await _user(session)
            skill = AgentSkill(
                user_id=user.id,
                url="https://example.com/SKILL.md",
                name="probe",
                description="old",
                content=_skill_md("probe", "old", "# old"),
                fetched_at=datetime.now(UTC) - timedelta(days=3),
                tags=[],
                enabled=True,
            )
            session.add(skill)
            await session.flush()
            session.add(SkillVersion(skill_id=skill.id, version_number=1, content=skill.content, description="old"))
            await session.commit()
            skill_id = skill.id

        fetched = _skill_md("probe", "new", "# new")
        async with db.sessions() as session:
            with patch("httpx.AsyncClient", return_value=_FakeAsyncClient(fetched)):
                assert await _refresh_stale_skills(session) == 1

        async with db.sessions() as session:
            versions = await _assert_head_holds_skill(session, skill_id)
            assert [v.version_number for v in versions] == [1, 2]
            assert versions[-1].content == fetched
            assert versions[-1].commit_message == "Refreshed from URL"


async def test_the_builtin_seed_versions_what_it_creates_and_what_it_rewrites():
    async with _database("skillver_seed") as db:
        async with db.sessions() as session:
            await _user(session, admin=True)
            await seed_builtin_skills(session)
            await session.commit()

        async with db.sessions() as session:
            seeded = list(
                (
                    await session.execute(
                        select(AgentSkill).where(
                            AgentSkill.is_company_managed.is_(True), AgentSkill.content.is_not(None)
                        )
                    )
                ).scalars()
            )
            assert seeded
            for skill in seeded:
                assert [v.version_number for v in await _assert_head_holds_skill(session, skill.id)] == [1]
            # An older release shipped, and versioned, other content: the next
            # sync rewrites it.
            target = seeded[0]
            target.content = "# shipped by an older release"
            (await _versions(session, target.id))[0].content = target.content
            await session.commit()
            target_id = target.id

        async with db.sessions() as session:
            await seed_builtin_skills(session)
            await session.commit()

        async with db.sessions() as session:
            versions = await _assert_head_holds_skill(session, target_id)
            assert [v.version_number for v in versions] == [1, 2]
            # A sync that changes nothing writes nothing.
            await seed_builtin_skills(session)
            await session.commit()
            assert len(await _versions(session, target_id)) == 2


async def test_the_agent_import_the_catalog_install_and_the_builder_write_version_one():
    async with _database("skillver_creates") as db:
        async with db.sessions() as session:
            user = await _user(session)
            bundle = {
                "version": 3,
                "agent": {"name": "Imported agent", "persona": "You help."},
                "skills": [{"name": "imported", "description": "d", "content": "# imported body"}],
            }
            await create_agent_from_bundle(session, user=user, bundle=bundle)
            await session.commit()
            agent = (await session.execute(select(Agent).where(Agent.user_id == user.id))).scalar_one()
            imported_skill_id = uuid.UUID(agent.skill_ids[0])

            source = AgentSkill(
                user_id=user.id,
                name="published",
                description="p",
                content="# published body",
                tags=[],
                enabled=True,
                is_public_catalog=True,
            )
            session.add(source)
            await session.commit()
            installed = await add_catalog_item_to_account(
                entity_type="skills", entity_id=str(source.id), body=None, user=user, db=session, _ai_gate=None
            )
            installed_skill_id = uuid.UUID(installed.id)
            user_id = user.id

        _, executor = build_agent_builder_tool(SimpleNamespace(), str(user_id))
        result = await executor.execute_tool(
            ToolCall(id=str(uuid.uuid4()), name="create_skill", arguments={"name": "built", "content": "# built body"})
        )
        assert "created successfully" in result.content

        async with db.sessions() as session:
            built_id = (await session.execute(select(AgentSkill.id).where(AgentSkill.name == "built"))).scalar_one()
            for skill_id in (imported_skill_id, installed_skill_id, built_id):
                versions = await _assert_head_holds_skill(session, skill_id)
                assert [v.version_number for v in versions] == [1]


async def test_two_writers_of_the_same_content_write_one_version():
    async with _database("skillver_race") as db:
        async with db.sessions() as session:
            user = await _user(session)
            # The skill already holds the new body; its newest version does not.
            skill = AgentSkill(user_id=user.id, name="raced", content="# new", tags=[], enabled=True)
            session.add(skill)
            await session.flush()
            session.add(SkillVersion(skill_id=skill.id, version_number=1, content="# old"))
            await session.commit()
            skill_id = skill.id

        async with db.sessions() as first, db.sessions() as second:
            a = (await first.execute(select(AgentSkill).where(AgentSkill.id == skill_id))).scalar_one()
            b = (await second.execute(select(AgentSkill).where(AgentSkill.id == skill_id))).scalar_one()
            assert await version_skill_if_changed(first, a, author_id=None) is not None
            # The second writer waits on the first's lock, then finds its version.
            waiting = asyncio.create_task(version_skill_if_changed(second, b, author_id=None))
            await asyncio.sleep(0.3)
            assert not waiting.done()
            await first.commit()
            assert await waiting is None
            await second.commit()

        async with db.sessions() as session:
            assert [v.version_number for v in await _assert_head_holds_skill(session, skill_id)] == [1, 2]


class _Upload:
    def __init__(self, payload: bytes):
        self.filename = "probe.zip"
        self._payload = payload

    async def read(self) -> bytes:
        return self._payload


def _package(*bodies: str) -> bytes:
    versions = [
        SkillPackageVersion(number=n, content=_skill_md("probe", f"d{n}", body), description=None, compatibility=None)
        for n, body in enumerate(bodies, start=1)
    ]
    return build_skill_package_zip(
        root_dir_name="probe", root_skill_content=versions[-1].content, resources=[], versions=versions
    )


async def _import(session, user, payload: bytes, on_collision: str):
    return await import_skill_package(
        request=None,
        response=Response(),
        file=_Upload(payload),
        on_collision=on_collision,
        new_name=None,
        user=user,
        db=session,
        _agentic_gate=None,
    )


async def _export(session, user, skill_id) -> bytes:
    response = await export_skill(skill_id=str(skill_id), format="zip", include_versionning=True, user=user, db=session)
    return b"".join([chunk async for chunk in response.body_iterator])


async def test_a_package_reimport_records_the_new_content_once_and_keeps_every_number():
    async with _database("skillver_reimport") as db:
        async with db.sessions() as session:
            user = await _user(session)
            first = await _import(session, user, _package("# one", "# two"), "cancel")
            skill_id = uuid.UUID(first.id)
            before = {v.version_number: v.content for v in await _versions(session, skill_id)}
            assert sorted(before) == [1, 2]

            # The skill's history plus one version made offline: only the new
            # content is recorded, the shared history is not appended again.
            await _import(session, user, _package("# one", "# two", "# three"), "replace")

        async with db.sessions() as session:
            versions = await _assert_head_holds_skill(session, skill_id)
            after = {v.version_number: v.content for v in versions}
            assert {n: after[n] for n in before} == before
            assert sorted(after) == [1, 2, 3]
            assert "# three" in after[3]

            # The same package again, and the skill's own export, write nothing.
            await _import(session, user, _package("# one", "# two", "# three"), "replace")
            await _import(session, user, await _export(session, user, skill_id), "replace")

        async with db.sessions() as session:
            assert len(await _versions(session, skill_id)) == 3


async def test_the_migration_gives_version_one_once_to_skills_without_any():
    revision = _load_revision()
    async with _database("skillver_migration") as db:
        async with db.sessions() as session:
            user = await _user(session)
            bare = AgentSkill(user_id=user.id, name="bare", description="b", content="# bare", tags=[], enabled=True)
            versioned = AgentSkill(user_id=user.id, name="versioned", content="# live", tags=[], enabled=True)
            unfetched = AgentSkill(
                user_id=user.id, name="unfetched", url="https://example.com/x.md", tags=[], enabled=True
            )
            session.add_all([bare, versioned, unfetched])
            await session.flush()
            session.add(SkillVersion(skill_id=versioned.id, version_number=3, content="# live"))
            await session.commit()
            ids = (bare.id, versioned.id, unfetched.id)

        async with db.engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            assert await conn.run_sync(lambda c: revision.backfill_in_batches(c, batch_size=1)) == 1
            assert await conn.run_sync(lambda c: revision.backfill_in_batches(c, batch_size=1)) == 0

        async with db.sessions() as session:
            assert [(v.version_number, v.content, v.description) for v in await _versions(session, ids[0])] == [
                (1, "# bare", "b")
            ]
            assert [v.version_number for v in await _versions(session, ids[1])] == [3]
            assert await _versions(session, ids[2]) == []

        def _downgrade(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                revision.downgrade()

        async with db.engine.begin() as conn:
            await conn.run_sync(_downgrade)
        async with db.sessions() as session:
            assert await _versions(session, ids[0]) == []
            assert [v.version_number for v in await _versions(session, ids[1])] == [3]
