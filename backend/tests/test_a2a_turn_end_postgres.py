"""Partner work of a turn that has no conversation, once the turn is over (#6786).

A consult, a background task, a scheduled one-off or an external agent's task may end while a
partner still works. A later run of the same agent and person then collects the answer, which is
announced once. Real delegation rows and the real delegation tool; the partner is a stub.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.a2a import providers
from app.a2a.client import callbacks, delegation
from app.a2a.client.delegation import CallingRun
from app.core import worker_shutdown
from app.models.a2a import MECHANISM_CALLED_BACK, OUTCOME_CANCELLED, A2ADelegation
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.integration import Integration
from app.models.orchestration import OrchestrationExecution
from app.models.user import User
from app.services import integration_tools, platform_events
from app.services.consult_partner_tasks import CONSULT_PARTNER_TASKS_KEY, TurnPartnerTasks, settle_turn
from app.tools.base import ToolCall
from tests.a2a_chat_gate import stub_chat_gate
from tests.a2a_client_stubs import PollClock, SlowPartnerTask, client_for, settings_row
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_TASK = "partner-task-1"
#: The turns that carry a run of their own, as their triggers name it.
_OWN_RUNS = ["a2a_external", "sub_agent", "scheduled_work_item"]


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    """A person, an agent and another, and one partner that answers when the test says so."""
    stub_chat_gate(monkeypatch)
    monkeypatch.setattr(delegation, "verdict_is_stale", lambda _s: False)
    monkeypatch.setattr(delegation, "outbound_headers", AsyncMock(return_value={"Authorization": "Bearer minted"}))
    monkeypatch.setattr(delegation, "asyncio", PollClock())
    monkeypatch.setattr(delegation.app_settings, "a2a_client_delegation_ceiling_seconds", 0.05)
    partner = SlowPartnerTask(task_id=_TASK)
    monkeypatch.setattr(httpx, "AsyncClient", client_for(partner.handler))
    target = settings_row(
        id=None, declared_name="Partner Agent", declared_skills=[], declared_description=None, target_id=None
    )
    monkeypatch.setattr(providers, "get_settings", AsyncMock(return_value=target))
    monkeypatch.setattr(providers, "outbound_targets", AsyncMock(return_value=[target]))
    monkeypatch.setattr(callbacks, "_target_of", AsyncMock(return_value=target))
    monkeypatch.setattr(delegation, "_target_for", AsyncMock(return_value=target))
    published: list[dict[str, Any]] = []
    seen: set[str | None] = set()

    async def _publish(name: str, data: dict[str, Any], *, event_id: str | None = None) -> str | None:
        assert name == platform_events.A2A_DELEGATION_COMPLETED
        if event_id not in seen:
            seen.add(event_id)
            published.append(data)
        return event_id

    monkeypatch.setattr(platform_events, "publish", _publish)
    async with (
        scratch_database("a2aturnend", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        users = [User(email=f"{uuid.uuid4().hex[:8]}@test.local", full_name="T", hashed_password="x") for _ in "ab"]
        session.add_all(users)
        await session.flush()
        agents = [Agent(id=uuid.uuid4(), name=name, user_id=users[0].id) for name in ("Agent", "Other")]
        integration = Integration(id=uuid.uuid4(), provider="oauth_a2a", name="partner", user_id=users[0].id)
        session.add_all([*agents, integration])
        await session.commit()
        session.expunge(integration)
        yield SimpleNamespace(
            sessions=db.sessions,
            user=users[0].id,
            stranger=users[1].id,
            agent=agents[0].id,
            other=agents[1].id,
            integration=integration,
            partner=partner,
            published=published,
        )
        await delegation.drain_background_a2a()


async def _run(world: SimpleNamespace, trigger: str = "sub_agent", *, agent: uuid.UUID | None = None) -> uuid.UUID:
    async with world.sessions() as db:
        run = AssignmentRun(
            agent_id=agent or world.agent, user_id=world.user, status="running", trigger_context={"type": trigger}
        )
        db.add(run)
        await db.commit()
        return run.id


async def _status(world: SimpleNamespace, run_id: uuid.UUID, status: str | None = None) -> str:
    async with world.sessions() as db:
        if status:
            await db.execute(update(AssignmentRun).where(AssignmentRun.id == run_id).values(status=status))
            await db.commit()
        return (await db.execute(select(AssignmentRun.status).where(AssignmentRun.id == run_id))).scalar_one()


class _Turn:
    """One turn with no conversation, its delegation tool built as a turn builds it."""

    def __init__(self, world: SimpleNamespace, run_id: uuid.UUID | None = None) -> None:
        self.world, self.run_id = world, run_id
        self.tasks = TurnPartnerTasks(run_id=str(run_id) if run_id else None)

    async def call(self, *, user: uuid.UUID | None = None, agent: uuid.UUID | None = None, **arguments: str) -> dict:
        executor = integration_tools._SafeIntegrationExecutor()
        context = {
            "agent_id": str(agent or self.world.agent),
            "user_id": str(user or self.world.user),
            CONSULT_PARTNER_TASKS_KEY: self.tasks,
        }
        async with self.world.sessions() as db:
            tools = await integration_tools._build_a2a_delegation_tool(
                db, "oauth_a2a", str(self.world.integration.id), executor, context
            )
            answer = await executor.execute_tool(ToolCall(id="c", name=tools[0].name, arguments=arguments))
        return json.loads(answer.content) if isinstance(answer.content, str) else answer.content

    async def send(self) -> dict:
        answer = await self.call(message="analyse this")
        assert answer["status"] == "still_running", answer
        return answer

    async def end(
        self, *, error: BaseException | None = None, failed: bool = False, cancel_event: asyncio.Event | None = None
    ) -> None:
        await settle_turn(self.tasks, error=error, failed=failed, cancel_event=cancel_event, run_id=self.run_id)


async def _rows(world: SimpleNamespace) -> list[A2ADelegation]:
    async with world.sessions() as db:
        rows = await db.execute(select(A2ADelegation).order_by(A2ADelegation.submitted_at))
        return list(rows.scalars().all())


async def _partner_answers(world: SimpleNamespace) -> None:
    """The partner finishes and calls back; the answer is read on the ordinary path."""
    world.partner.finish("the partner's answer")
    [row] = await _rows(world)
    async with world.sessions() as db:
        await callbacks.on_partner_finished(db, await db.get(A2ADelegation, row.id), mechanism=MECHANISM_CALLED_BACK)
        await db.commit()


async def _collect(world: SimpleNamespace, **calling: Any) -> Any:
    fields: dict[str, Any] = {"agent_id": world.agent, "user_id": world.user, "run_ref": uuid.uuid4(), **calling}
    async with world.sessions() as db:
        result = await delegation.delegate(
            db, world.integration, settings_row(), continue_task_id=_TASK, calling=CallingRun(**fields)
        )
        await db.commit()
        return result


@pytest.mark.parametrize("trigger", [None, *_OWN_RUNS])
async def test_a_later_run_collects_the_answer_which_is_announced_once(
    world: SimpleNamespace, trigger: str | None
) -> None:
    run_id = await _run(world, trigger) if trigger else None
    turn = _Turn(world, run_id)
    handed_back = await turn.send()
    assert "reach you without you asking" not in handed_back["detail"]
    assert "a2a.delegation.completed" in handed_back["if_this_run_ends_first"]
    await turn.end()
    if run_id:
        await _status(world, run_id, "completed")
    await _partner_answers(world)

    [event] = world.published
    assert (event["partner_task_id"], event["agent_id"]) == (_TASK, str(world.agent))
    assert event["run_id"] == (str(run_id) if run_id else None)
    sent = len([c for c in world.partner.operations if "send" in c.lower()])
    collected = await _collect(world)
    assert collected.succeeded, collected.detail
    assert "the partner's answer" in (collected.result_text or "")
    assert len([c for c in world.partner.operations if "send" in c.lower()]) == sent, "sent a second time"


async def test_another_agent_and_another_person_stay_refused(world: SimpleNamespace) -> None:
    turn = _Turn(world)
    await turn.send()
    await turn.end()
    for stranger in ({"agent_id": world.other}, {"user_id": world.stranger}):
        refused = await _collect(world, **stranger)
        assert refused.partner_reason == "continuation_not_owned"
        assert "Do not resend" in (refused.detail or "")


@pytest.mark.parametrize("trigger", [None, "sub_agent"])
async def test_a_turn_still_running_keeps_its_task(world: SimpleNamespace, trigger: str | None) -> None:
    await _Turn(world, await _run(world, trigger) if trigger else None).send()
    assert (await _collect(world)).partner_reason == "continuation_not_owned"
    other = _Turn(world, await _run(world))
    for arguments in ({}, {"message": "one more thing"}, {}):
        refused = await other.call(continue_task_id=_TASK, **arguments)
        assert refused["refusal"] == "continuation_not_owned", refused
        assert "Do not resend" in refused["detail"]


async def test_the_caller_s_run_is_never_recorded(world: SimpleNamespace) -> None:
    turn = _Turn(world, await _run(world, agent=world.other))
    await turn.send()
    [row] = await _rows(world)
    assert row.run_ref is None


@pytest.mark.parametrize("trigger", _OWN_RUNS)
async def test_an_answer_during_the_turn_leaves_its_run_running(world: SimpleNamespace, trigger: str) -> None:
    run_id = await _run(world, trigger)
    await _Turn(world, run_id).send()
    await _partner_answers(world)

    assert await _status(world, run_id) == "running"
    async with world.sessions() as db:
        assert (await db.execute(select(func.count()).select_from(OrchestrationExecution))).scalar_one() == 0
    assert world.published == []


@pytest.mark.parametrize("trigger", [None, "sub_agent"])
@pytest.mark.parametrize("collected", [True, False])
async def test_an_answer_during_the_turn_is_announced_only_when_the_turn_did_not_read_it(
    world: SimpleNamespace, trigger: str | None, collected: bool
) -> None:
    run_id = await _run(world, trigger) if trigger else None
    turn = _Turn(world, run_id)
    await turn.send()
    await _partner_answers(world)
    if collected:
        answer = await turn.call(continue_task_id=_TASK)
        assert answer["status"] == "completed", answer
    assert world.published == []
    await turn.end()
    assert len(world.published) == (0 if collected else 1)


async def test_a_turn_resumed_on_another_worker_still_settles_its_task(world: SimpleNamespace) -> None:
    run_id = await _run(world)
    cut = _Turn(world, run_id)
    await cut.send()
    await cut.end(error=worker_shutdown.TurnWoundDown())
    [row] = await _rows(world)
    assert (row.turn_ended_at, row.cancel_pending_at) == (None, None)

    await _partner_answers(world)
    resumed = _Turn(world, run_id)
    answer = await resumed.call(continue_task_id=_TASK)
    assert answer["status"] == "completed", answer
    await resumed.end()
    assert world.published == []


@pytest.mark.parametrize("how", ["failed", "raised", "stopped", "run_cancelled"])
async def test_a_stopped_or_failed_turn_cancels_its_task_and_announces_nothing(
    world: SimpleNamespace, how: str
) -> None:
    run_id = await _run(world) if how == "run_cancelled" else None
    turn = _Turn(world, run_id)
    await turn.send()
    event = asyncio.Event()
    if how == "stopped":
        event.set()
    if run_id:
        await _status(world, run_id, "cancelled")
    await turn.end(error=RuntimeError("x") if how == "raised" else None, failed=how == "failed", cancel_event=event)
    await delegation.drain_background_a2a()

    [row] = await _rows(world)
    assert row.outcome == OUTCOME_CANCELLED
    assert any("cancel" in c.lower() for c in world.partner.operations)
    assert world.published == []


async def test_a_lost_lease_is_a_cut_not_a_stop(world: SimpleNamespace) -> None:
    turn = _Turn(world, await _run(world))
    await turn.send()
    event = asyncio.Event()
    event.set()
    await turn.end(cancel_event=event)
    [row] = await _rows(world)
    assert (row.turn_ended_at, row.cancel_pending_at, row.outcome) == (None, None, None)


async def test_an_external_cancel_reaches_the_partner_task(world: SimpleNamespace) -> None:
    from app.a2a.tasks import cascade_cancel

    run_id = await _run(world, "a2a_external")
    await _Turn(world, run_id).send()
    async with world.sessions() as db:
        cancelled = await cascade_cancel(db, [run_id])
        await db.commit()
    [row] = await _rows(world)
    assert row.cancel_pending_at is not None
    delegation.spawn_run_cancel(cancelled)
    await delegation.drain_background_a2a()
    [row] = await _rows(world)
    assert row.outcome == OUTCOME_CANCELLED
