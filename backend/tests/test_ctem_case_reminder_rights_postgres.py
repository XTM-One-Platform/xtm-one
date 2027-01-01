# SPDX-License-Identifier: Apache-2.0

"""The reminder of a case takes the right an update of the case takes, whoever holds the timer tools.

The right is the one of the person a chat turn or a run acts for. Built-in and custom agents, and the
assignments of built-in and custom fleets, follow the same rule. A real chat turn and a real assignment
run wire the tools on PostgreSQL (only the model and the peripherals are stubbed); the tools are then
called as the model would call them.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.agents import builtin_agents
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.fleet import Fleet, FleetMember
from app.models.group import Group, GroupMember
from app.models.mcp_server import MCPServer
from app.models.platform_timer import PlatformTimer
from app.models.role import GroupRole, Role
from app.models.user import User
from app.services import builtin_tools
from app.services import capabilities as caps
from app.services.ctem.cases import case_stall
from app.services.ctem.core import access
from app.services.workspaces import create_workspace
from app.tools.base import ToolCall
from tests import test_assignment_run_bindings_postgres as runs
from tests import test_chat_bindings_postgres as chats
from tests.agentic_gate_stub import stub_agentic_gate
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

RIGHTS: dict[str, list[str]] = {
    "decide": ["ctem.cases.view", "ctem.cases.decide"],
    "view": ["ctem.signals.view", "ctem.cases.view"],
}
#: What a person is told, ``None`` when they may change a case.
ANSWER = {"admin": None, "decide": None, "view": access.VIEW_ONLY_MESSAGE, "nobody": access.NO_ACCESS_MESSAGE}
DUE = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
LATER = DUE + timedelta(days=5)
PAYLOAD = {"action": "read the scan", "waiting_for": "The next scan."}


class _Desk:
    def __init__(self, sessions: Any, people: dict[str, uuid.UUID], server: uuid.UUID) -> None:
        self.sessions, self.people, self.server = sessions, people, server
        #: ``(person, executor)`` of every timer tool set a turn or a run wired.
        self.wired: list[tuple[str, Any]] = []

    async def agent(self, *, builtin: bool, owner: str) -> uuid.UUID:
        """An agent holding the timer tools: company-managed when built-in, its owner's when custom."""
        async with self.sessions() as session:
            agent = Agent(
                name=f"agent-{uuid.uuid4().hex[:6]}",
                slug=f"agent-{uuid.uuid4().hex[:8]}",
                persona="You are an agent.",
                enabled=True,
                user_id=self.people[owner],
                is_builtin=builtin,
                is_company_managed=builtin,
                shared_user_ids=None if builtin else [str(p) for p in self.people.values()],
                builtin_tool_ids=["shared_state"],
                mcp_server_ids=[str(self.server)],
                handover_agent_ids=[],
                integration_bindings={},
                output_format="markdown",
                memory_short_term_enabled=False,
                memory_medium_term_enabled=False,
                memory_persistent_enabled=False,
                memory_user_enabled=False,
            )
            session.add(agent)
            await session.commit()
            return agent.id

    async def fleet_assignment(self, agent_id: uuid.UUID, *, builtin: bool, owner: str, run_as: str | None) -> Any:
        """A fleet led by the agent, and its assignment hearing the case reminders."""
        seeded = next(a for a in builtin_agents.CTEM_F1_ASSIGNMENTS if a["name"] == builtin_agents.CTEM_LOOP_REMINDER)
        async with self.sessions() as session:
            space = await create_workspace(session, user_id=self.people[owner], name="Fleet")
            slug = f"fleet-{uuid.uuid4().hex[:8]}"
            fleet = Fleet(
                user_id=self.people[owner],
                slug=slug,
                name=slug,
                workspace_id=space.id,
                orchestrator_agent_id=agent_id,
            )
            session.add(fleet)
            await session.flush()
            assignment = Assignment(
                agent_id=agent_id,
                user_id=self.people[owner],
                run_as_user_id=self.people[run_as] if run_as else None,
                is_company_managed=builtin,
                name=seeded["name"] if builtin else "My reminders",
                trigger_type="platform_event",
                trigger_config=seeded["trigger_config"],
                prompt=seeded["prompt"] if builtin else "Follow the case up.",
                enabled=True,
                dry_run=False,
                timeout_seconds=300,
                retry_on_failure=False,
                max_retries=0,
                notify_on_complete=False,
                execution_count=0,
            )
            session.add_all([FleetMember(fleet_id=fleet.id, agent_id=agent_id, role="member"), assignment])
            await session.commit()
            return assignment.id

    async def armed(self, agent_id: uuid.UUID, key: str) -> tuple[Any, ...] | None:
        """``(id, due, payload, person)`` of the armed timer *key*."""
        query = select(PlatformTimer).where(
            PlatformTimer.agent_id == agent_id, PlatformTimer.correlation_key == key, PlatformTimer.state == "armed"
        )
        async with self.sessions() as session:
            row = (await session.execute(query)).scalar_one_or_none()
            return None if row is None else (row.id, row.due_at, row.payload, row.user_id)


@pytest.fixture
async def desk(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Desk]:
    stub_agentic_gate(monkeypatch)
    async with scratch_database("casereminder", tables=ALL_TABLES, extensions=("vector",)) as db:
        people: dict[str, uuid.UUID] = {}
        async with db.sessions() as session:
            # The default role carries no CTEM right here.
            session.add(
                Role(name="Default", capabilities=["chat.use"], builtin_key=caps.DEFAULT_KEY, platform_default=True)
            )
            for name in ANSWER:
                user = User(
                    email=f"{name}@example.com",
                    full_name=name.title(),
                    hashed_password="x",
                    role="admin" if name == "admin" else "user",
                )
                session.add(user)
                await session.flush()
                people[name] = user.id
                if name in RIGHTS:
                    group, role = Group(name=f"{name} group"), Role(name=f"{name} role", capabilities=RIGHTS[name])
                    session.add_all([group, role])
                    await session.flush()
                    session.add_all(
                        [GroupMember(group_id=group.id, user_id=user.id), GroupRole(group_id=group.id, role_id=role.id)]
                    )
            server = MCPServer(name="server", user_id=people["admin"])
            session.add(server)
            await session.commit()
        made = _Desk(db.sessions, people, server.id)
        build = builtin_tools.build_timer_tools

        def spy(user_id: str, agent_id: str, **kwargs: Any) -> Any:
            definitions, executor = build(user_id, agent_id, **kwargs)
            made.wired.append((user_id, executor))
            return definitions, executor

        monkeypatch.setattr(builtin_tools, "build_timer_tools", spy)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        caps.invalidate_cache()
        yield made
        caps.invalidate_cache()


async def _call(executor: Any, name: str, **arguments: Any) -> str:
    return str((await executor.execute_tool(ToolCall(id="1", name=name, arguments=arguments))).content)


def _key() -> str:
    [key] = case_stall.reminder_keys(str(uuid.uuid4()))
    return key


async def _check(desk: _Desk, agent_id: uuid.UUID, person: str) -> None:
    """Every change of a case reminder through the tools wired for *person*, then the keys that are no case's."""
    [(acting, executor)] = desk.wired
    assert acting == str(desk.people[person])
    answer, key, fresh = ANSWER[person], _key(), _key()
    arm = {"due_at": LATER.isoformat(), "payload": {"action": "another step"}}
    async with desk.sessions() as session:
        # Armed by a run that acted for the administrator.
        session.add(
            PlatformTimer(
                user_id=desk.people["admin"],
                agent_id=agent_id,
                correlation_key=key,
                due_at=DUE,
                payload=PAYLOAD,
                state="armed",
            )
        )
        await session.commit()
    before = await desk.armed(agent_id, key)
    assert before is not None

    if answer is None:
        assert (await _call(executor, "arm_timer", correlation_key=fresh, **arm)).startswith("Armed timer")
        assert (await _call(executor, "arm_timer", correlation_key=key, if_absent=True, **arm)).startswith("Not armed:")
        assert await desk.armed(agent_id, key) == before
        assert (await _call(executor, "arm_timer", correlation_key=key, **arm)).startswith("Re-armed timer")
        moved = await desk.armed(agent_id, key)
        assert moved is not None and moved[1:] == (LATER, arm["payload"], desk.people[person])
        assert (await _call(executor, "cancel_timer", timer_id=str(moved[0]))).startswith("Cancelled timer")
        assert (await _call(executor, "cancel_timer", correlation_key=fresh)).startswith("Cancelled timer")
        assert await desk.armed(agent_id, key) is None and await desk.armed(agent_id, fresh) is None
    else:
        refused = f"Refused: {answer} Nothing was changed."
        for name, arguments in (
            ("arm_timer", {"correlation_key": fresh, **arm}),
            ("arm_timer", {"correlation_key": key, **arm}),
            ("arm_timer", {"correlation_key": f"  {key} ", **arm}),
            ("arm_timer", {"correlation_key": key, "if_absent": True, **arm}),
            ("cancel_timer", {"correlation_key": key}),
            ("cancel_timer", {"timer_id": str(before[0])}),
        ):
            assert await _call(executor, name, **arguments) == refused, (name, arguments)
        assert await desk.armed(agent_id, key) == before and await desk.armed(agent_id, fresh) is None
        assert key in await _call(executor, "list_timers")

    other = "schedule:thread-42"
    assert (await _call(executor, "arm_timer", correlation_key=other, **arm)).startswith("Armed timer")
    assert (await _call(executor, "arm_timer", correlation_key=other, **arm)).startswith("Re-armed timer")
    assert (await _call(executor, "cancel_timer", correlation_key=other)).startswith("Cancelled timer")


@pytest.mark.parametrize("person", ["admin", "decide", "view", "nobody"])
@pytest.mark.parametrize("builtin", [True, False], ids=["built-in-agent", "custom-agent"])
async def test_in_chat_the_right_is_the_one_of_the_person_chatting(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch, builtin: bool, person: str
) -> None:
    from app.services.agent_chat import run_agent_chat

    agent_id = await desk.agent(builtin=builtin, owner="admin")
    chats._stub_turn(monkeypatch)
    async with desk.sessions() as session:
        agent = await session.get(Agent, agent_id)
        with pytest.raises(chats._StopTurnError):
            await run_agent_chat(
                session, str(desk.people[person]), agent, [], "hello", meter_quota=False, prebuilt_llm=chats._LLM
            )
    await _check(desk, agent_id, person)


@pytest.mark.parametrize(
    ("builtin", "owner", "run_as", "person"),
    [
        (True, "admin", None, "admin"),
        (True, "admin", "decide", "decide"),
        (True, "admin", "view", "view"),
        (False, "decide", None, "decide"),
        (False, "admin", "decide", "decide"),
        (False, "view", None, "view"),
        (False, "nobody", None, "nobody"),
        (False, "decide", "view", "view"),
    ],
    ids=[
        "built-in-fleet-owner",
        "built-in-fleet-run-as",
        "built-in-fleet-run-as-view",
        "custom-fleet-owner",
        "custom-fleet-run-as",
        "custom-fleet-owner-view",
        "custom-fleet-owner-without-access",
        "custom-fleet-run-as-view",
    ],
)
async def test_a_fleet_assignment_has_the_right_of_the_person_its_run_acts_for(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch, builtin: bool, owner: str, run_as: str | None, person: str
) -> None:
    """The run acts for the assignment's run-as user, else for its owner."""
    agent_id = await desk.agent(builtin=builtin, owner=owner)
    assignment_id = await desk.fleet_assignment(agent_id, builtin=builtin, owner=owner, run_as=run_as)
    runs._stub_scheduling(monkeypatch)
    await runs._run_as_trigger(desk.sessions, assignment_id, None)
    async with desk.sessions() as session:
        run = (
            await session.execute(select(AssignmentRun).where(AssignmentRun.assignment_id == assignment_id))
        ).scalar_one()
        assert run.user_id == desk.people[person]
    await runs._execute(monkeypatch, desk.sessions, run.id)
    await _check(desk, agent_id, person)
