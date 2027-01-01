# SPDX-License-Identifier: Apache-2.0

"""The reminder of a case asks what an update of the case asks, whoever holds the timer tools.

The right and the sight of the case are those of the person a chat turn or a run acts for. Built-in and
custom agents, and the assignments of built-in and custom fleets, follow the same rule. A real chat turn
and a real assignment run wire the tools on PostgreSQL (only the model and the peripherals are stubbed);
the tools are then called as the model would call them.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from app.agents import builtin_agents
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.fleet import Fleet, FleetMember
from app.models.group import Group, GroupMember
from app.models.mcp_server import MCPServer
from app.models.organization import Organization
from app.models.platform_timer import PlatformTimer
from app.models.role import GroupRole, Role
from app.models.user import User
from app.services import builtin_tools
from app.services import capabilities as caps
from app.services.ctem.cases import case_locks, case_stall, view_generation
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
MOVE: dict[str, Any] = {"due_at": LATER.isoformat(), "payload": {"action": "another step"}}


class _Desk:
    def __init__(self, sessions: Any, people: dict[str, uuid.UUID], server: uuid.UUID, org: uuid.UUID) -> None:
        self.sessions, self.people, self.server, self.org = sessions, people, server, org
        #: ``(person, executor)`` of every timer tool set a turn or a run wired.
        self.wired: list[tuple[str, Any]] = []

    async def case(self, *, seen: bool = True, demo: bool = False) -> uuid.UUID:
        """An open case: its one issue is a recorded signal, or (*seen* false) an issue nobody here reads."""
        async with self.sessions() as session:
            case = CtemCase(
                organization_id=self.org,
                vertical="cyber",
                title="Upgrade the server",
                remediation_kind="upgrade",
                keys=[f"upgrade:{uuid.uuid4()}"],
                state="remediating",
                state_since=DUE - timedelta(days=3),
                demo=demo,
            )
            session.add(case)
            await session.flush()
            source, issue = "opencti", str(uuid.uuid4())
            if seen:
                signal = CtemSignal(
                    organization_id=self.org,
                    case_id=case.id,
                    trigger_path="new_vulnerability",
                    lens="inside",
                    source_provider="opencti",
                    subject_kind="vulnerability",
                    subject_ref="CVE-2026-1001",
                    subject_label="CVE-2026-1001",
                    dedupe_key=uuid.uuid4().hex,
                    state="case_opened",
                    evidence={"cve_id": "CVE-2026-1001"},
                    recorded_via="listener",
                    recorded_by="system",
                )
                session.add(signal)
                await session.flush()
                source, issue = "signal", str(signal.id)
            session.add(CtemCaseIssue(case_id=case.id, source=source, external_id=issue, open=True))
            await session.commit()
            return case.id

    async def arm(self, agent_id: uuid.UUID, key: str) -> tuple[Any, ...]:
        """The timer *key*, armed by a run that acted for the administrator."""
        async with self.sessions() as session:
            session.add(
                PlatformTimer(
                    user_id=self.people["admin"],
                    agent_id=agent_id,
                    correlation_key=key,
                    due_at=DUE,
                    payload=PAYLOAD,
                    state="armed",
                )
            )
            await session.commit()
        armed = await self.armed(agent_id, key)
        assert armed is not None
        return armed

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
            org = Organization(name="Org", role="primary")
            session.add_all([server, org])
            await session.commit()
        made = _Desk(db.sessions, people, server.id, org.id)
        build = builtin_tools.build_timer_tools

        def spy(user_id: str, agent_id: str, **kwargs: Any) -> Any:
            definitions, executor = build(user_id, agent_id, **kwargs)
            made.wired.append((user_id, executor))
            return definitions, executor

        monkeypatch.setattr(builtin_tools, "build_timer_tools", spy)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        # No cache: each read builds the view of its person.
        monkeypatch.setattr(view_generation, "redis", AsyncMock(return_value=None))
        caps.invalidate_cache()
        yield made
        caps.invalidate_cache()


async def _call(executor: Any, name: str, **arguments: Any) -> str:
    return str((await executor.execute_tool(ToolCall(id="1", name=name, arguments=arguments))).content)


def _key(case_id: object) -> str:
    [key] = case_stall.reminder_keys(str(case_id))
    return key


async def _chat(desk: _Desk, monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, person: str) -> None:
    """One chat turn of *person* with the agent, up to the wiring of its tools."""
    from app.services.agent_chat import run_agent_chat

    chats._stub_turn(monkeypatch)
    async with desk.sessions() as session:
        agent = await session.get(Agent, agent_id)
        with pytest.raises(chats._StopTurnError):
            await run_agent_chat(
                session, str(desk.people[person]), agent, [], "hello", meter_quota=False, prebuilt_llm=chats._LLM
            )


async def _refuses_every_change(desk: _Desk, executor: Any, agent_id: uuid.UUID, case_id: object, why: str) -> None:
    """Arm, move, ``if_absent`` and cancel (by key, by id) answer *why*, and the reminder stays as it was."""
    key, refused = _key(case_id), f"Refused: {why} Nothing was changed."
    assert await _call(executor, "arm_timer", correlation_key=key, **MOVE) == refused
    assert await desk.armed(agent_id, key) is None
    before = await desk.arm(agent_id, key)
    for name, arguments in (
        ("arm_timer", {"correlation_key": key, **MOVE}),
        ("arm_timer", {"correlation_key": f"  {key} ", **MOVE}),
        ("arm_timer", {"correlation_key": key, "if_absent": True, **MOVE}),
        ("cancel_timer", {"correlation_key": key}),
        ("cancel_timer", {"timer_id": str(before[0])}),
    ):
        assert await _call(executor, name, **arguments) == refused, (name, arguments)
    assert await desk.armed(agent_id, key) == before
    assert key in await _call(executor, "list_timers")


async def _allows_every_change(desk: _Desk, executor: Any, agent_id: uuid.UUID, case_id: object, person: str) -> None:
    key = _key(case_id)
    assert (await _call(executor, "arm_timer", correlation_key=key, **MOVE)).startswith("Armed timer")
    assert (await _call(executor, "cancel_timer", correlation_key=key)).startswith("Cancelled timer")
    before = await desk.arm(agent_id, key)
    assert (await _call(executor, "arm_timer", correlation_key=key, if_absent=True, **MOVE)).startswith("Not armed:")
    assert await desk.armed(agent_id, key) == before
    assert (await _call(executor, "arm_timer", correlation_key=key, **MOVE)).startswith("Re-armed timer")
    moved = await desk.armed(agent_id, key)
    assert moved is not None and moved[1:] == (LATER, MOVE["payload"], desk.people[person])
    assert (await _call(executor, "cancel_timer", timer_id=str(moved[0]))).startswith("Cancelled timer")
    assert await desk.armed(agent_id, key) is None


async def _check(desk: _Desk, agent_id: uuid.UUID, person: str) -> None:
    """Every change of a case reminder through the tools wired for *person*, then the keys that are no case's."""
    [(acting, executor)] = desk.wired
    assert acting == str(desk.people[person])
    answer, case_id = ANSWER[person], await desk.case()
    if answer is None:
        await _allows_every_change(desk, executor, agent_id, case_id, person)
        # A case the person does not see, and one that does not exist: the answer of a case update.
        for unknown in (await desk.case(seen=False), uuid.uuid4()):
            await _refuses_every_change(desk, executor, agent_id, unknown, f"No case {unknown}.")
    else:
        await _refuses_every_change(desk, executor, agent_id, case_id, answer)

    other = "schedule:thread-42"
    assert (await _call(executor, "arm_timer", correlation_key=other, **MOVE)).startswith("Armed timer")
    assert (await _call(executor, "arm_timer", correlation_key=other, **MOVE)).startswith("Re-armed timer")
    assert (await _call(executor, "cancel_timer", correlation_key=other)).startswith("Cancelled timer")


@pytest.mark.parametrize("person", ["admin", "decide", "view", "nobody"])
@pytest.mark.parametrize("builtin", [True, False], ids=["built-in-agent", "custom-agent"])
async def test_in_chat_the_right_is_the_one_of_the_person_chatting(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch, builtin: bool, person: str
) -> None:
    agent_id = await desk.agent(builtin=builtin, owner="admin")
    await _chat(desk, monkeypatch, agent_id, person)
    await _check(desk, agent_id, person)


@pytest.mark.parametrize("person", ["admin", "decide"])
async def test_the_reminder_of_a_demo_copy_is_an_administrators(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch, person: str
) -> None:
    agent_id, copy = await desk.agent(builtin=False, owner="admin"), await desk.case(demo=True)
    await _chat(desk, monkeypatch, agent_id, person)
    [(_acting, executor)] = desk.wired
    if person == "admin":
        await _allows_every_change(desk, executor, agent_id, copy, person)
    else:
        await _refuses_every_change(desk, executor, agent_id, copy, f"No case {copy}.")


async def test_the_key_of_a_reminder_names_its_case_in_full(desk: _Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id, case_id = await desk.agent(builtin=False, owner="admin"), await desk.case()
    await _chat(desk, monkeypatch, agent_id, "decide")
    [(_acting, executor)] = desk.wired
    short = str(case_id)[:8]
    said = await _call(executor, "arm_timer", correlation_key=_key(short), **MOVE)
    assert said.startswith(f"Refused: No case {short}:") and "full id" in said
    # A second reminder of a case carries a suffix after the id.
    assert (await _call(executor, "arm_timer", correlation_key=f"{_key(case_id)}:2", **MOVE)).startswith("Armed timer")


async def _until_waiting(session: Any) -> None:
    """Return once another transaction of this database waits for a lock."""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    for _ in range(200):
        if await session.scalar(waiting):
            return
        # The view is read once per transaction.
        await session.rollback()
        await asyncio.sleep(0.05)
    raise AssertionError("the reminder did not wait for the case")


@pytest.mark.parametrize("name", ["arm_timer", "cancel_timer"])
async def test_a_case_that_changes_during_the_call_is_read_as_it_was_committed(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The case leaves the person's sight while the call waits for it: refused, the reminder as it was."""
    agent_id, case_id = await desk.agent(builtin=False, owner="admin"), await desk.case()
    await _chat(desk, monkeypatch, agent_id, "decide")
    [(_acting, executor)] = desk.wired
    key = _key(case_id)
    before = await desk.arm(agent_id, key)
    async with desk.sessions() as writer:
        case = (await writer.execute(select(CtemCase).where(CtemCase.id == case_id).with_for_update())).scalar_one()
        case.demo = True
        await writer.flush()
        call = asyncio.create_task(_call(executor, name, correlation_key=key, **(MOVE if name == "arm_timer" else {})))
        async with desk.sessions() as observer:
            await _until_waiting(observer)
        await writer.commit()
    assert await call == f"Refused: No case {case_id}. Nothing was changed."
    assert await desk.armed(agent_id, key) == before


async def test_a_case_held_by_another_write_answers_busy(desk: _Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(case_locks, "CASE_LOCK_TIMEOUT", "300ms")
    agent_id, case_id = await desk.agent(builtin=False, owner="admin"), await desk.case()
    await _chat(desk, monkeypatch, agent_id, "decide")
    [(_acting, executor)] = desk.wired
    key = _key(case_id)
    before = await desk.arm(agent_id, key)
    async with desk.sessions() as writer:
        await writer.execute(select(CtemCase).where(CtemCase.id == case_id).with_for_update())
        for name, arguments in (("arm_timer", MOVE), ("cancel_timer", {})):
            said = await _call(executor, name, correlation_key=key, **arguments)
            assert said.startswith(f"Busy: case {case_id} is being written") and "Retry" in said, said
        await writer.rollback()
    assert await desk.armed(agent_id, key) == before


@pytest.mark.parametrize("own", [True, False], ids=["own-organization", "another-organization"])
async def test_the_survivor_of_a_merged_case_is_named_in_its_organization_alone(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    agent_id, survivor, merged = await desk.agent(builtin=False, owner="admin"), await desk.case(), uuid.uuid4()
    async with desk.sessions() as session:
        if not own:
            other = Organization(name="Other", role="tracked", relationship="customer")
            session.add(other)
            await session.flush()
            case = await session.get(CtemCase, survivor)
            case.organization_id = other.id
        session.add(CtemCaseEvent(case_id=survivor, actor="system", kind="merge", from_value=str(merged)))
        await session.commit()
    await _chat(desk, monkeypatch, agent_id, "decide")
    [(_acting, executor)] = desk.wired
    said = await _call(executor, "arm_timer", correlation_key=_key(merged), **MOVE)
    if own:
        assert said.startswith(f"Refused: Case {merged} was merged into {survivor}"), said
    else:
        assert said == f"Refused: No case {merged}. Nothing was changed."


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
