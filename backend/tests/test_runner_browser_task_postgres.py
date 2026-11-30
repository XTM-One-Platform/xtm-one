"""The task of a ``browser_control`` command, and the close of its browser, on real rows.

``test_runner_browser_task.py`` fakes the reads; here the delegation chains, the
conversations, the runners and the commands are real rows in PostgreSQL, the
commands are dispatched by ``dispatch_command`` and delivered by
``claim_next_command``, as a runner gets them. What is pinned:

* every command of one delegation tree is delivered with one task: a scheduled
  run and its sub-agents, a chat and the agent it consults, a flow's agent
  node and its sub-agent;
* a web chat is attended, a Slack chat is not; a run whose trigger payload
  claims a chat (a webhook body) keeps a task of its own;
* a flow sub-agent's browser command is stamped with its flow at dispatch;
* an ended run, or flow run, sends ``close`` to each runner its tree opened a
  browser on, and to no other.

Same scratch-database recipe as ``test_runner_presence_postgres.py``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.config import settings
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.chat import Conversation
from app.models.runner import Runner, RunnerCommand
from app.models.user import User
from app.services import runner_transport
from app.services.runner_transport import chat_handover_context
from app.services.runners import RUNNER_FEATURE_BROWSER_CLOSE, BrowserTask, with_browser_task
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NAVIGATE = {"action": "navigate", "url": "https://portal.example/"}


@dataclass
class World:
    user: uuid.UUID
    agent: uuid.UUID
    scheduled: uuid.UUID
    sub_agent: uuid.UUID
    sub_sub_agent: uuid.UUID
    chat_turn: uuid.UUID
    consulted: uuid.UUID
    flow: uuid.UUID
    flow_node_turn: uuid.UUID
    flow_sub_agent: uuid.UUID
    webhook: uuid.UUID
    web_chat: uuid.UUID
    slack_chat: uuid.UUID


@pytest.fixture
async def maker(monkeypatch):
    # The wake goes to Redis, which the unit suite never reaches; the rows
    # are what a runner's long-poll reads anyway.
    monkeypatch.setattr(runner_transport, "_notify_new_command", AsyncMock())
    monkeypatch.setattr(settings, "runner_max_inflight_commands", 0)
    async with scratch_database("browsertask", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _seed(maker) -> World:
    async with maker() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"browser-{uuid.uuid4().hex[:8]}@test.local",
            full_name="Browser Task Test",
            hashed_password="x",
        )
        db.add(user)
        await db.flush()
        agent = Agent(id=uuid.uuid4(), name="Browser", user_id=user.id)
        db.add(agent)
        await db.flush()

        async def run(*, parent=None, context=None, payload=None) -> uuid.UUID:
            row = AssignmentRun(
                id=uuid.uuid4(),
                assignment_id=None,
                agent_id=agent.id,
                user_id=user.id,
                parent_run_id=parent,
                trigger_context=context,
                trigger_payload=payload,
                status="running",
                started_at=datetime.now(UTC),
            )
            db.add(row)
            await db.flush()
            return row.id

        web_chat = Conversation(id=uuid.uuid4(), user_id=user.id, agent_id=agent.id, channel="web")
        slack_chat = Conversation(id=uuid.uuid4(), user_id=user.id, agent_id=agent.id, channel="slack")
        db.add_all([web_chat, slack_chat])
        await db.flush()

        scheduled = await run(context={"type": "schedule"})
        sub_agent = await run(parent=scheduled, context={"type": "delegation"})
        sub_sub_agent = await run(parent=sub_agent, context={"type": "delegation"})
        # A chat turn that consults another agent: the run it creates for that
        # names the chat, as ``agent_chat._ensure_chat_parent_run`` writes it.
        chat_turn = await run(
            context=chat_handover_context(),
            payload={"trigger_type": "chat_handover", "conversation_id": str(web_chat.id)},
        )
        consulted = await run(parent=chat_turn, context={"type": "delegation"})
        flow = uuid.uuid4()
        flow_node_turn = await run(
            context=chat_handover_context(flow),
            payload={"trigger_type": "chat_handover", "conversation_id": None},
        )
        flow_sub_agent = await run(parent=flow_node_turn, context={"type": "delegation"})
        # A webhook whose body claims to be a chat's handover run.
        webhook = await run(
            context={"type": "webhook"},
            payload={"trigger_type": "chat_handover", "conversation_id": str(web_chat.id), "flow_run_id": str(flow)},
        )
        await db.commit()
        return World(
            user=user.id,
            agent=agent.id,
            scheduled=scheduled,
            sub_agent=sub_agent,
            sub_sub_agent=sub_sub_agent,
            chat_turn=chat_turn,
            consulted=consulted,
            flow=flow,
            flow_node_turn=flow_node_turn,
            flow_sub_agent=flow_sub_agent,
            webhook=webhook,
            web_chat=web_chat.id,
            slack_chat=slack_chat.id,
        )


async def _runner(maker, world: World, *, closes: bool = True) -> uuid.UUID:
    async with maker() as db:
        runner = Runner(
            user_id=world.user,
            name=f"desk-{uuid.uuid4().hex[:6]}",
            platform="windows",
            key_prefix="run-test",
            key_hash="hash",
            status="online",
            is_active=True,
            capabilities=["browser_control", "run_shell"],
            host_facts={"runner_features": [RUNNER_FEATURE_BROWSER_CLOSE] if closes else []},
        )
        db.add(runner)
        await db.commit()
        return runner.id


async def _dispatch(world: World, runner_id, *, kind="browser_control", payload=None, **context) -> uuid.UUID:
    command_id, status = await runner_transport.dispatch_command(
        runner_id=runner_id,
        kind=kind,
        payload=payload or NAVIGATE,
        user_id=world.user,
        agent_id=world.agent,
        **context,
    )
    assert status == "pending"
    return uuid.UUID(command_id)


async def _claim(maker, runner_id) -> dict:
    async with maker() as db:
        delivered = await runner_transport.claim_next_command(db, runner_id)
    assert delivered is not None
    return delivered


async def _deliver(maker, world: World, runner_id, *, payload=None, **context) -> dict:
    """Dispatch a browser command and deliver it, as the runner gets it."""
    command_id = await _dispatch(world, runner_id, payload=payload, **context)
    delivered = await _claim(maker, runner_id)
    assert delivered["id"] == str(command_id)
    return delivered["payload"]


def _task_of(task: BrowserTask) -> str:
    return with_browser_task({}, task)["task"]


async def test_every_command_of_one_delegation_tree_drives_one_browser(maker):
    world = await _seed(maker)
    runner = await _runner(maker, world)

    async def deliver(**context) -> dict:
        return await _deliver(maker, world, runner, **context)

    # A scheduled run, its sub-agent and theirs: one task, nobody there. The
    # deepest one also names a chat, which does not make it the chat's.
    scheduled = await deliver(assignment_run_id=world.scheduled)
    assert scheduled["task"] == _task_of(BrowserTask("run", str(world.scheduled)))
    assert scheduled["attended"] is False
    assert (await deliver(assignment_run_id=world.sub_agent))["task"] == scheduled["task"]
    deep = await deliver(assignment_run_id=world.sub_sub_agent, conversation_id=world.web_chat)
    assert (deep["task"], deep["attended"]) == (scheduled["task"], False)

    # A web chat and the agent it consults: the chat's browser, a person there.
    chat = await deliver(conversation_id=world.web_chat)
    assert chat["attended"] is True
    assert chat["task"] != scheduled["task"]
    consulted = await deliver(assignment_run_id=world.consulted)
    assert (consulted["task"], consulted["attended"]) == (chat["task"], True)

    # A Slack chat: nobody at the runner's screen.
    slack = await deliver(conversation_id=world.slack_chat)
    assert slack["attended"] is False
    assert slack["task"] not in {chat["task"], scheduled["task"]}

    # A flow's agent node and what it delegates: the flow's browser.
    flow = await deliver(flow_run_id=world.flow)
    assert flow["task"] == _task_of(BrowserTask("flow", str(world.flow)))
    assert (await deliver(assignment_run_id=world.flow_sub_agent))["task"] == flow["task"]

    # A webhook body claiming a chat or a flow is not believed.
    webhook = await deliver(assignment_run_id=world.webhook)
    assert webhook["task"] == _task_of(BrowserTask("run", str(world.webhook)))
    assert webhook["attended"] is False

    # No run, flow or chat (an evaluation): its user and agent's own.
    alone = await deliver()
    assert alone["task"] == _task_of(BrowserTask("agent", f"{world.user}:{world.agent}"))


async def test_a_flow_sub_agents_browser_command_is_stamped_with_its_flow(maker):
    world = await _seed(maker)
    runner = await _runner(maker, world)
    browser = await _dispatch(world, runner, assignment_run_id=world.flow_sub_agent)
    shell = await _dispatch(
        world, runner, kind="run_shell", payload={"command": "hostname"}, assignment_run_id=world.flow_sub_agent
    )
    of_a_run = await _dispatch(world, runner, assignment_run_id=world.sub_agent)
    async with maker() as db:
        flows = dict(
            (
                await db.execute(
                    select(RunnerCommand.id, RunnerCommand.flow_run_id).where(
                        RunnerCommand.id.in_([browser, shell, of_a_run])
                    )
                )
            ).all()
        )
    assert flows == {browser: world.flow, shell: None, of_a_run: None}


async def test_the_run_tree_is_read_down_the_delegation_chain(maker):
    world = await _seed(maker)
    async with maker() as db:
        tree = await runner_transport._run_tree(db, world.scheduled)
        leaf = await runner_transport._run_tree(db, world.sub_sub_agent)
    assert sorted(tree) == sorted([world.scheduled, world.sub_agent, world.sub_sub_agent])
    assert leaf == [world.sub_sub_agent]


async def _closes(maker, runner_id) -> list[RunnerCommand]:
    async with maker() as db:
        rows = (
            await db.execute(
                select(RunnerCommand)
                .where(RunnerCommand.runner_id == runner_id, RunnerCommand.kind == "browser_control")
                .order_by(RunnerCommand.created_at)
            )
        ).scalars()
        return [row for row in rows if (row.payload or {}).get("action") == "close"]


async def test_an_ended_run_closes_the_browser_its_tree_opened_and_no_other(maker):
    world = await _seed(maker)
    opened_by_sub_agent = await _runner(maker, world)
    closed_already = await _runner(maker, world)
    older_build = await _runner(maker, world, closes=False)
    other_task = await _runner(maker, world)
    never_delivered = await _runner(maker, world)

    await _deliver(maker, world, opened_by_sub_agent, assignment_run_id=world.sub_sub_agent)
    await _deliver(maker, world, closed_already, assignment_run_id=world.scheduled)
    await _deliver(maker, world, closed_already, payload={"action": "close"}, assignment_run_id=world.sub_agent)
    await _deliver(maker, world, older_build, assignment_run_id=world.scheduled)
    await _deliver(maker, world, other_task, assignment_run_id=world.webhook)
    await _dispatch(world, never_delivered, assignment_run_id=world.scheduled)

    assert await runner_transport.close_task_browsers(run_id=world.scheduled) == 1
    sent = await _closes(maker, opened_by_sub_agent)
    assert len(sent) == 1
    assert sent[0].assignment_run_id == world.scheduled
    assert sent[0].user_id == world.user
    # Delivered with the task of the browser it closes.
    closing = await _claim(maker, opened_by_sub_agent)
    assert closing["payload"]["task"] == _task_of(BrowserTask("run", str(world.scheduled)))
    for untouched in (closed_already, older_build, other_task, never_delivered):
        assert len(await _closes(maker, untouched)) == (1 if untouched == closed_already else 0)

    # Once closed, a second ending sends nothing more.
    assert await runner_transport.close_task_browsers(run_id=world.scheduled) == 0


async def test_an_ended_flow_closes_the_browsers_of_its_agent_nodes_and_their_sub_agents(maker):
    world = await _seed(maker)
    node_runner = await _runner(maker, world)
    sub_agent_runner = await _runner(maker, world)
    await _deliver(maker, world, node_runner, flow_run_id=world.flow)
    await _deliver(maker, world, sub_agent_runner, assignment_run_id=world.flow_sub_agent)

    assert await runner_transport.close_task_browsers(flow_run_id=world.flow) == 2
    flow_task = _task_of(BrowserTask("flow", str(world.flow)))
    for runner in (node_runner, sub_agent_runner):
        closing = await _claim(maker, runner)
        assert closing["payload"] == {"action": "close", "task": flow_task, "attended": False}
