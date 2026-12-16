"""Custom tool versioning and per-user sharing, against real PostgreSQL.

- Creating a tool records v1; an edit of its behaviour adds a version, an edit
  of its sharing does not; a tool that predates the history keeps what the
  first edit replaces.
- A NON-admin the tool is shared with to use it reads the history but neither
  edits nor restores; one it is shared with to modify it does all three; a
  stranger gets the 404.
- A rollback restores the snapshot as a new version and drops the test report.
- The migration creates the table on an existing install and re-runs cleanly.

``integration``-marked and skipped when PostgreSQL is unreachable, like its
neighbours.
"""

from __future__ import annotations

import importlib.util
import pathlib
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.api.v1 import custom_tool_versions as versions_api
from app.api.v1 import custom_tools as tools_api
from app.api.v1.schemas.custom_tool import CustomToolCreate, CustomToolUpdate
from app.api.v1.schemas.versioning import RollbackRequest
from app.core.config import settings
from app.models.custom_tool import CustomTool
from app.models.user import User
from tests.test_a2a_hooks_postgres import _temp_database

pytestmark = pytest.mark.integration

REVISION = (
    pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "z3600ctver01_add_custom_tool_versions.py"
)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(tools_api, "log_audit", _noop)
    monkeypatch.setattr(versions_api, "log_audit", _noop)


def _user(name: str) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4().hex[:8]}@example.com",
        full_name=name.title(),
        hashed_password="x",
        role="user",
    )


async def _create(db, user: User, **fields) -> str:
    body = CustomToolCreate(name="Lookup", description="d", js_function="console.log(1)", **fields)
    return (await tools_api.create_custom_tool(body, request=None, user=user, db=db, _agentic_gate=None)).id


async def _update(db, user: User, tool_id: str, **fields):
    return await tools_api.update_custom_tool(tool_id, CustomToolUpdate(**fields), request=None, user=user, db=db)


async def _history(db, user: User, tool_id: str):
    return await versions_api.get_custom_tool_versions(tool_id, user=user, db=db, limit=20, offset=0)


async def _rollback(db, user: User, tool_id: str, number: int):
    return await versions_api.rollback_custom_tool_version(
        tool_id, number, RollbackRequest(), request=None, user=user, db=db
    )


async def _status_of(coroutine) -> int:
    with pytest.raises(HTTPException) as refused:
        await coroutine
    return refused.value.status_code


@pytest.mark.asyncio
async def test_a_shared_tool_by_tier_and_its_history():
    async with _temp_database() as sm:
        async with sm() as db:
            owner, reader, editor, stranger = (_user(n) for n in ("owner", "reader", "editor", "stranger"))
            db.add_all([owner, reader, editor, stranger])
            await db.commit()

        async with sm() as db:
            tool_id = await _create(
                db,
                owner,
                shared_user_ids=[str(reader.id), str(editor.id)],
                shared_user_permissions={str(reader.id): "read_only", str(editor.id): "config"},
            )

        # Use only: the tool and its history are theirs to read, not to change.
        async with sm() as db:
            seen = await tools_api.get_custom_tool(tool_id, user=reader, db=db)
            assert seen.can_manage is False
        async with sm() as db:
            assert await _status_of(_update(db, reader, tool_id, js_function="x")) == 403
        async with sm() as db:
            assert [v.version_number for v in (await _history(db, reader, tool_id)).items] == [1]
            first = await versions_api.get_custom_tool_version_detail(tool_id, 1, user=reader, db=db)
            assert "console.log(1)" in first.content
        async with sm() as db:
            assert await _status_of(_rollback(db, reader, tool_id, 1)) == 403
        async with sm() as db:
            assert await _status_of(_history(db, stranger, tool_id)) == 404

        # Modify: edits, and the history says who made them.
        async with sm() as db:
            await _update(db, editor, tool_id, js_function="console.log(2)", commit_message="two")
        # Nothing versioned in a sharing or a chat-visibility edit.
        async with sm() as db:
            await _update(db, editor, tool_id, hide_from_chat=True)
        async with sm() as db:
            history = await _history(db, editor, tool_id)
            assert [(v.version_number, v.commit_message, v.author_name, v.is_active) for v in history.items] == [
                (2, "two", "Editor", True),
                (1, "Initial version", "Owner", False),
            ]
            diff = await versions_api.diff_custom_tool_versions(
                tool_id, from_version=1, to_version=2, user=reader, db=db
            )
            assert (diff.added, diff.removed) == (1, 1)

        async with sm() as db:
            diff = versions_api.diff_custom_tool_versions(tool_id, from_version=1, to_version=2, user=stranger, db=db)
            assert await _status_of(diff) == 404
        async with sm() as db:
            detail = versions_api.get_custom_tool_version_detail(tool_id, 1, user=stranger, db=db)
            assert await _status_of(detail) == 404

        async with sm() as db:
            tool = await db.get(CustomTool, uuid.UUID(tool_id))
            tool.last_test_status = "passed"
            await db.commit()
        async with sm() as db:
            head = await _rollback(db, editor, tool_id, 1)
            assert (head.version_number, head.commit_message) == (3, "Rollback to version 1")
        async with sm() as db:
            tool = await db.get(CustomTool, uuid.UUID(tool_id))
            assert tool.js_function == "console.log(1)"
            assert tool.last_test_status is None


@pytest.mark.asyncio
async def test_a_tool_without_history_keeps_what_its_first_edit_replaces():
    async with _temp_database() as sm:
        async with sm() as db:
            owner = _user("owner")
            db.add(owner)
            await db.flush()
            tool = CustomTool(user_id=owner.id, name="Old", description="d", js_function="old")
            db.add(tool)
            await db.commit()
            tool_id = str(tool.id)

        async with sm() as db:
            await _update(db, owner, tool_id, js_function="new")
        async with sm() as db:
            history = await _history(db, owner, tool_id)
            assert [v.version_number for v in history.items] == [2, 1]
            first = await versions_api.get_custom_tool_version_detail(tool_id, 1, user=owner, db=db)
            assert "old" in first.content
            assert first.author_name is None


@pytest.mark.asyncio
async def test_retention_keeps_the_latest_and_the_locked(monkeypatch):
    async with _temp_database() as sm:
        async with sm() as db:
            owner = _user("owner")
            db.add(owner)
            await db.commit()
        async with sm() as db:
            tool_id = await _create(db, owner)
        async with sm() as db:
            admin = _user("admin")
            admin.role = "admin"
            db.add(admin)
            await db.commit()
            await versions_api.lock_custom_tool_version(tool_id, 1, request=None, user=admin, db=db)
        monkeypatch.setattr(settings, "prompt_version_retention_count", 1)
        for code in ("two", "three"):
            async with sm() as db:
                await _update(db, owner, tool_id, js_function=code)
        async with sm() as db:
            assert [v.version_number for v in (await _history(db, owner, tool_id)).items] == [3, 1]


@pytest.mark.asyncio
async def test_the_migration_creates_the_table_and_reruns():
    spec = importlib.util.spec_from_file_location(REVISION.stem, REVISION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def _run(sync_conn, step: str) -> None:
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        with Operations.context(MigrationContext.configure(sync_conn)):
            getattr(module, step)()

    async with _temp_database() as sm:
        engine = sm.kw["bind"]
        for step in ("downgrade", "downgrade", "upgrade", "upgrade"):
            async with engine.begin() as conn:
                await conn.run_sync(_run, step)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM custom_tool_versions")) == 0
        # The migrated table takes what the model writes.
        async with sm() as db:
            owner = _user("owner")
            db.add(owner)
            await db.commit()
        async with sm() as db:
            tool_id = await _create(db, owner)
        async with sm() as db:
            assert (await _history(db, owner, tool_id)).total == 1
