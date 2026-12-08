"""A pipeline step naming a custom tool follows the rule of the agent's custom tools.

The step runs as one of the agent's own tools, so a save may only pin a custom
tool its writer could bind through ``custom_tool_ids`` (three-tier visibility,
admins any), and a copy leaves out a step its copier could not pin, as it does
the copy's other bindings. The visibility predicate reads the sharing columns,
which a mock session cannot show: this runs against PostgreSQL, with the
scratch-database recipe of ``test_agent_duplicate_bindings_postgres.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import agents as agents_api
from app.models.agent import Agent
from app.models.custom_tool import CustomTool
from app.models.group import Group, GroupMember
from app.models.user import User
from app.services.integration_credentials import (
    PIPELINE_CUSTOM_TOOL_NOT_VISIBLE_DETAIL,
    pipeline_refs_refusal,
)
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def _temp_database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database(
        "pipetool",
        tables=ALL_TABLES,
        extensions=("vector",),
        bind_app_sessions=False,
    ) as db:
        yield db.sessions


@dataclass
class _World:
    owner: uuid.UUID
    member: uuid.UUID
    admin: uuid.UUID
    agent: uuid.UUID
    tools: dict[str, str]


def _user(name: str, *, role: str = "user") -> User:
    return User(
        email=f"{name}-{uuid.uuid4().hex[:8]}@test.local",
        full_name=name.title(),
        hashed_password="x",
        role=role,
    )


def _ref(tool_id: str) -> dict:
    return {"source": "custom_tool", "tool_id": tool_id}


async def _seed(sessions) -> _World:
    """The owner's private tool, a tool shared with the member's group, a
    company-managed one and the member's own; the owner's agent, shared with
    the group, prepares with the private tool and finalizes with the company one."""
    async with sessions() as session:
        owner, member, admin = _user("owner"), _user("member"), _user("admin", role="admin")
        session.add_all([owner, member, admin])
        await session.flush()
        group = Group(name=f"analysts-{uuid.uuid4().hex[:8]}")
        session.add(group)
        await session.flush()
        session.add(GroupMember(group_id=group.id, user_id=member.id))
        rows = {
            "private": CustomTool(name="Owner tool", user_id=owner.id),
            "shared": CustomTool(name="Shared tool", user_id=owner.id, shared_group_ids=[str(group.id)]),
            "company": CustomTool(name="Company tool", user_id=None, is_company_managed=True),
            "member": CustomTool(name="Member tool", user_id=member.id),
        }
        session.add_all(rows.values())
        await session.flush()
        tools = {key: str(row.id) for key, row in rows.items()}
        agent = Agent(
            name="Shared pipeline",
            user_id=owner.id,
            shared_group_ids=[str(group.id)],
            shared_group_permissions={str(group.id): "config"},
            prepare_tool_ref=_ref(tools["private"]),
            finalize_tool_ref=_ref(tools["company"]),
            skip_llm=True,
        )
        session.add(agent)
        await session.commit()
        return _World(owner.id, member.id, admin.id, agent.id, tools)


async def _refusal(sessions, user_id, refs, *, stored=(), is_admin=False):
    async with sessions() as session:
        return await pipeline_refs_refusal(session, user_id, is_admin=is_admin, refs=refs, stored=list(stored))


async def test_a_writer_cannot_pin_a_custom_tool_they_could_not_bind():
    async with _temp_database() as sessions:
        world = await _seed(sessions)
        refused = await _refusal(sessions, world.member, [_ref(world.tools["private"])])
    assert refused == PIPELINE_CUSTOM_TOOL_NOT_VISIBLE_DETAIL


async def test_a_custom_tool_the_writer_could_bind_and_a_stored_or_dangling_pin_save():
    async with _temp_database() as sessions:
        world = await _seed(sessions)
        visible = [_ref(world.tools[k]) for k in ("shared", "company", "member")]
        assert await _refusal(sessions, world.member, visible) is None
        # A pin the agent already held is never re-checked, in any spelling.
        held = _ref(world.tools["private"])
        assert await _refusal(sessions, world.member, [_ref(world.tools["private"].upper())], stored=[held]) is None
        # An id naming no custom tool loads nothing at run time.
        assert await _refusal(sessions, world.member, [_ref(str(uuid.uuid4()))]) is None
        assert await _refusal(sessions, world.admin, [_ref(world.tools["private"])], is_admin=True) is None


async def _duplicate(sessions, user_id, agent_id):
    async with sessions() as session:
        user = await session.get(User, user_id)
        response = await agents_api.duplicate_agent(
            agent_id=str(agent_id),
            request=None,
            user=user,
            db=session,
            _agentic_gate=None,
        )
    async with sessions() as session:
        copy = await session.get(Agent, uuid.UUID(response.id))
    return response, copy


async def test_a_member_copy_leaves_out_the_pipeline_step_they_could_not_pin():
    async with _temp_database() as sessions:
        world = await _seed(sessions)
        response, copy = await _duplicate(sessions, world.member, world.agent)

    assert copy.prepare_tool_ref is None
    assert copy.finalize_tool_ref == _ref(world.tools["company"])
    # With no prepare step left, the copy runs its LLM loop.
    assert copy.skip_llm is False
    assert response.warnings == ["1 pipeline step of the original agent was not copied: you cannot use it."]


async def test_the_owner_copy_keeps_its_pipeline():
    async with _temp_database() as sessions:
        world = await _seed(sessions)
        response, copy = await _duplicate(sessions, world.owner, world.agent)

    assert copy.prepare_tool_ref == _ref(world.tools["private"])
    assert copy.finalize_tool_ref == _ref(world.tools["company"])
    assert copy.skip_llm is True
    assert response.warnings == []
