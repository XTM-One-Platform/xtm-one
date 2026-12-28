"""A file an agent stored names that agent, so the agent can delete it (#7088).

A turn of an agent account has neither a conversation nor a run: its files were
stored with nothing naming the agent, and ``delete_conversation_file`` refused
them. Rows are written and deleted by the real tools against PostgreSQL; only
the object store is a stand-in.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.file_attachment import FileAttachment
from app.models.user import User
from app.services.builtin_tools import _shared, build_generate_file_tool, media
from app.services.integration_tools import FILE_RUN_CONTEXT_KEY, _a2a_calling_run, _make_persist_file_fn
from app.tools.base import CallableToolExecutor, CompositeToolExecutor, ToolCall, ToolDefinition, storing_agent_id
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


class _Store:
    """The object store: keys to bytes."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def upload(self, data, filename, content_type=None, prefix=""):
        key = f"{prefix}/{uuid.uuid4().hex}-{filename}"
        self.objects[key] = data
        return key

    async def stat(self, key):
        return {"size": len(self.objects[key])} if key in self.objects else None


@pytest.fixture
async def world(monkeypatch):
    store = _Store()
    monkeypatch.setattr("app.services.file_storage.file_storage.upload", store.upload)
    monkeypatch.setattr("app.services.file_storage.file_storage.stat", store.stat)

    async def _purge(keys):
        return len([store.objects.pop(key) for key in list(keys) if key in store.objects])

    monkeypatch.setattr("app.services.file_cleanup.purge_storage_objects", _purge)
    async with scratch_database("storedby", tables=ALL_TABLES, extensions=("vector",)) as db:
        monkeypatch.setattr(_shared, "_own_session", db.sessions)
        monkeypatch.setattr(media, "_own_session", db.sessions)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        async with db.sessions() as session:
            people = [
                User(email=f"{name}-{uuid.uuid4().hex[:8]}@test.local", full_name=name, hashed_password="x")
                for name in ("owner", "stranger")
            ]
            session.add_all(people)
            await session.flush()
            agents = [
                Agent(name=name, slug=f"{name}-{uuid.uuid4().hex[:8]}", user_id=people[0].id)
                for name in ("keeper", "other")
            ]
            session.add_all(agents)
            await session.flush()
            run = AssignmentRun(id=uuid.uuid4(), agent_id=agents[0].id, user_id=people[0].id, status="running")
            session.add(run)
            await session.commit()
            ids = {
                "owner": people[0].id,
                "stranger": people[1].id,
                "keeper": agents[0].id,
                "other": agents[1].id,
                "run": run.id,
            }
        yield SimpleNamespace(sessions=db.sessions, store=store, **ids)


def _tools(world, agent_id, user_id, *, run_id=None) -> CompositeToolExecutor:
    """The file tools as a turn of *agent_id* for *user_id* has them."""
    composite = CompositeToolExecutor(agent_id=agent_id)
    composite.add_tools(
        *build_generate_file_tool(
            None, str(user_id), agent_id=str(agent_id), assignment_run_id=str(run_id) if run_id else None
        )
    )

    async def _download() -> str:
        # What an integration's download tool does with the context of the turn.
        context = {"user_id": str(user_id), "agent_id": str(agent_id), FILE_RUN_CONTEXT_KEY: run_id}
        ref = await _make_persist_file_fn(context)("contract.pdf", b"%PDF", "application/pdf")
        return ref.file_id

    executor = CallableToolExecutor()
    executor.register("download", _download)
    definition = ToolDefinition(name="download", description="d", input_schema={"type": "object", "properties": {}})
    composite.add_tools([definition], executor)
    return composite


async def _call(composite, name, **arguments):
    return await composite.execute_tool(ToolCall(id="c", name=name, arguments=arguments))


async def _rows(world) -> list[FileAttachment]:
    from sqlalchemy import select

    async with world.sessions() as session:
        return list((await session.execute(select(FileAttachment))).scalars())


async def _write(world, agent_id, user_id) -> FileAttachment:
    result = await _call(_tools(world, agent_id, user_id), "generate_file", filename="log.txt", content="raw lines")
    assert not result.is_error, result.content
    (row,) = await _rows(world)
    return row


async def _refused(world, composite, row) -> None:
    result = await _call(composite, "delete_conversation_file", file_id=str(row.id))
    assert result.is_error and "no file" in result.content
    assert [r.id for r in await _rows(world)] == [row.id] and row.s3_object_name in world.store.objects


@pytest.mark.asyncio
@pytest.mark.parametrize("later_run", [False, True], ids=["same-turn", "later-run"])
async def test_an_agent_deletes_the_file_it_stored_without_a_conversation_or_a_run(world, later_run):
    row = await _write(world, world.keeper, world.owner)
    assert (row.conversation_id, row.assignment_run_id) == (None, None)
    assert row.stored_by_agent_id == world.keeper

    tools = _tools(world, world.keeper, world.owner, run_id=world.run if later_run else None)
    result = await _call(tools, "delete_conversation_file", file_id=str(row.id))

    assert not result.is_error, result.content
    assert await _rows(world) == [] and world.store.objects == {}


@pytest.mark.asyncio
async def test_the_agent_owner_deletes_what_it_stored_for_someone_else(world):
    row = await _write(world, world.keeper, world.stranger)
    result = await _call(_tools(world, world.keeper, world.owner), "delete_conversation_file", file_id=str(row.id))
    assert not result.is_error, result.content


@pytest.mark.asyncio
async def test_a_download_of_a_delegated_run_carries_the_run_and_is_deleted_by_its_agent(world):
    tools = _tools(world, world.keeper, world.owner, run_id=world.run)
    assert not (await _call(tools, "download")).is_error
    (row,) = await _rows(world)
    assert (row.assignment_run_id, row.stored_by_agent_id) == (world.run, world.keeper)

    result = await _call(tools, "delete_conversation_file", file_id=str(row.id))
    assert not result.is_error, result.content
    assert await _rows(world) == []


@pytest.mark.asyncio
async def test_another_agent_or_a_person_with_no_right_gets_no_file(world):
    row = await _write(world, world.keeper, world.owner)
    await _refused(world, _tools(world, world.other, world.owner), row)
    await _refused(world, _tools(world, world.keeper, world.stranger), row)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["chat", "channel:teams"])
async def test_a_persons_upload_stays_theirs(world, source):
    async with world.sessions() as session:
        row = FileAttachment(
            id=uuid.uuid4(),
            user_id=world.owner,
            filename="mine.txt",
            content_type="text/plain",
            size=1,
            s3_object_name="up/mine.txt",
            source=source,
        )
        session.add(row)
        await session.commit()
    world.store.objects["up/mine.txt"] = b"x"
    await _refused(world, _tools(world, world.keeper, world.owner), row)


@pytest.mark.asyncio
async def test_a_deleted_agent_leaves_the_file_to_its_owner(world):
    row = await _write(world, world.other, world.owner)
    async with world.sessions() as session:
        await session.delete(await session.get(Agent, world.other))
        await session.commit()
    (left,) = await _rows(world)
    assert (left.id, left.stored_by_agent_id) == (row.id, None)


@pytest.mark.asyncio
async def test_a_nested_agent_stores_as_itself_and_the_caller_is_restored(world):
    seen: list = []

    def _composite(agent_id, body) -> CompositeToolExecutor:
        executor = CallableToolExecutor()
        executor.register("step", body)
        composite = CompositeToolExecutor(agent_id=agent_id)
        composite.add_tools(
            [ToolDefinition(name="step", description="d", input_schema={"type": "object", "properties": {}})], executor
        )
        return composite

    async def _inner() -> str:
        seen.append(storing_agent_id())
        return "ok"

    async def _outer() -> str:
        await _call(_composite(world.other, _inner), "step")
        seen.append(storing_agent_id())
        return "ok"

    await _call(_composite(world.keeper, _outer), "step")
    assert seen == [world.other, world.keeper]
    assert storing_agent_id() is None


def test_the_run_of_a_file_is_not_the_run_the_other_readers_act_on():
    """A delegated turn's partner tasks keep no run: the key is the file's alone."""
    context = {"agent_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4()), FILE_RUN_CONTEXT_KEY: str(uuid.uuid4())}
    calling = _a2a_calling_run(context)
    assert calling is not None and calling.run_ref is None
