"""Audit entries of the agents and assignments the agent builder creates and deletes (#6000).

``POST /agents`` and ``POST /assignments`` write a ``create`` audit entry; the
builder's ``create_agent`` and ``create_assignment`` tools wrote none, so an
agent created by an agent on behalf of a person left no trace in the audit
log. Here the tools run on a real session and the ``AuditLog`` rows are read
back: one per create or delete, as the person the tools act for, with the
acting agent and run in ``details``.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

import app.services.builtin_tools as builtin_tools_module
from app.models.agent import Agent
from app.models.agent_template import AgentTemplate
from app.models.assignment import Assignment
from app.models.audit_log import AuditLog
from app.models.user import User
from app.tools.base import ToolCall
from tests.test_provisioning_postgres import _temp_database

pytestmark = pytest.mark.integration

ACTING_AGENT = uuid.UUID("6000aaaa-0000-4000-8000-000000000001")
ACTING_RUN = uuid.UUID("6000aaaa-0000-4000-8000-000000000002")


async def _user(sessionmaker) -> User:
    async with sessionmaker() as session:
        user = User(
            id=uuid.uuid4(),
            email=f"audit-{uuid.uuid4().hex[:8]}@test.local",
            full_name="Audit Test",
            hashed_password="x",
        )
        session.add(user)
        await session.commit()
        return user


async def _builder(user_id: uuid.UUID, name: str, arguments: dict, **context) -> str:
    _, executor = builtin_tools_module.build_agent_builder_tool(None, str(user_id), **context)
    result = await executor.execute_tool(ToolCall(id=str(uuid.uuid4()), name=name, arguments=arguments))
    return result.content


async def _audit(sessionmaker, entity_type: str, action: str) -> list[AuditLog]:
    async with sessionmaker() as session:
        return list(
            (
                await session.execute(
                    select(AuditLog)
                    .where(AuditLog.entity_type == entity_type, AuditLog.action == action)
                    .order_by(AuditLog.created_at)
                )
            )
            .scalars()
            .all()
        )


async def _only(sessionmaker, model, **where):
    async with sessionmaker() as session:
        query = select(model)
        for column, value in where.items():
            query = query.where(getattr(model, column) == value)
        return (await session.execute(query)).scalar_one()


_CONTEXT = {"agent_id": str(ACTING_AGENT), "run_id": str(ACTING_RUN)}
_ACTING = {"via": "agent", "via_agent_id": str(ACTING_AGENT), "run_id": str(ACTING_RUN)}


@pytest.mark.asyncio
async def test_create_agent_writes_one_create_entry_naming_the_acting_agent():
    async with _temp_database("aca_agent") as sessionmaker:
        user = await _user(sessionmaker)

        content = await _builder(user.id, "create_agent", {"name": "Case watcher"}, **_CONTEXT)

        assert "created successfully" in content
        agent = await _only(sessionmaker, Agent, user_id=user.id)
        (entry,) = await _audit(sessionmaker, "agent", "create")
        assert (entry.user_id, entry.entity_id, entry.entity_name) == (user.id, agent.id, "Case watcher")
        assert entry.details["template_slug"] is None
        assert entry.details["slug"] == agent.slug
        assert entry.details["assignment_count"] == 0
        assert {k: entry.details[k] for k in _ACTING} == _ACTING


@pytest.mark.asyncio
async def test_create_agent_from_a_template_names_the_template():
    async with _temp_database("aca_template") as sessionmaker:
        user = await _user(sessionmaker)
        async with sessionmaker() as session:
            session.add(
                AgentTemplate(
                    id=uuid.uuid4(),
                    slug="weekly-digest",
                    name="Weekly digest",
                    default_persona="You write the weekly digest.",
                    enabled=True,
                )
            )
            await session.commit()

        await _builder(
            user.id,
            "create_agent",
            {"name": "Digest", "template_slug": "weekly-digest", "create_default_assignments": False},
            **_CONTEXT,
        )

        (entry,) = await _audit(sessionmaker, "agent", "create")
        assert entry.details["template_slug"] == "weekly-digest"
        assert entry.details["via_agent_id"] == str(ACTING_AGENT)


@pytest.mark.asyncio
async def test_a_chat_without_a_run_names_the_agent_alone():
    async with _temp_database("aca_no_run") as sessionmaker:
        user = await _user(sessionmaker)

        await _builder(user.id, "create_agent", {"name": "Chat built"}, agent_id=str(ACTING_AGENT))

        (entry,) = await _audit(sessionmaker, "agent", "create")
        assert entry.details["via"] == "agent"
        assert entry.details["via_agent_id"] == str(ACTING_AGENT)
        assert "run_id" not in entry.details


@pytest.mark.asyncio
async def test_create_and_delete_assignment_write_one_entry_each():
    async with _temp_database("aca_assignment") as sessionmaker:
        user = await _user(sessionmaker)
        await _builder(user.id, "create_agent", {"name": "Owner of the assignment"})
        agent = await _only(sessionmaker, Agent, user_id=user.id)

        content = await _builder(
            user.id,
            "create_assignment",
            {"agent_id": str(agent.id), "name": "On new case", "prompt": "Triage it.", "trigger_type": "manual"},
            **_CONTEXT,
        )
        assert "successfully" in content
        assignment = await _only(sessionmaker, Assignment, agent_id=agent.id)

        (created,) = await _audit(sessionmaker, "assignment", "create")
        assert (created.user_id, created.entity_id, created.entity_name) == (
            user.id,
            assignment.id,
            "On new case",
        )
        assert created.details["agent_id"] == str(agent.id)
        assert created.details["trigger_type"] == "manual"
        assert {k: created.details[k] for k in _ACTING} == _ACTING

        content = await _builder(user.id, "delete_assignment", {"assignment_id": str(assignment.id)}, **_CONTEXT)
        assert "deleted" in content
        (deleted,) = await _audit(sessionmaker, "assignment", "delete")
        assert deleted.entity_id == assignment.id
        assert deleted.details["trigger_type"] == "manual"
        assert {k: deleted.details[k] for k in _ACTING} == _ACTING


@pytest.mark.asyncio
async def test_delete_agent_names_the_acting_agent_in_its_entry():
    async with _temp_database("aca_delete") as sessionmaker:
        user = await _user(sessionmaker)
        await _builder(user.id, "create_agent", {"name": "Short lived"})
        agent = await _only(sessionmaker, Agent, user_id=user.id)

        await _builder(user.id, "delete_agent", {"agent_id": str(agent.id)}, **_CONTEXT)

        (entry,) = await _audit(sessionmaker, "agent", "delete")
        assert entry.entity_id == agent.id
        assert {k: entry.details[k] for k in _ACTING} == _ACTING
