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

import pytest
from sqlalchemy import func, select

from app.a2a.client import delegation
from app.core import worker_shutdown
from app.models.a2a import OUTCOME_CANCELLED
from app.models.orchestration import OrchestrationExecution
from app.services import integration_tools
from app.services.consult_partner_tasks import CONSULT_PARTNER_TASKS_KEY, TurnPartnerTasks, settle_turn
from app.tools.base import ToolCall
from tests.a2a_turn_end_world import OWN_RUNS, TASK, collect, partner_answers, partner_world, rows, run, status

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    async with partner_world(monkeypatch) as made:
        yield made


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


@pytest.mark.parametrize("trigger", [None, *OWN_RUNS])
async def test_a_later_run_collects_the_answer_which_is_announced_once(
    world: SimpleNamespace, trigger: str | None
) -> None:
    run_id = await run(world, trigger) if trigger else None
    turn = _Turn(world, run_id)
    handed_back = await turn.send()
    assert "reach you without you asking" not in handed_back["detail"]
    assert "a2a.delegation.completed" in handed_back["if_this_run_ends_first"]
    await turn.end()
    if run_id:
        await status(world, run_id, "completed")
    await partner_answers(world)

    [event] = world.published
    assert (event["partner_task_id"], event["agent_id"]) == (TASK, str(world.agent))
    assert event["run_id"] == (str(run_id) if run_id else None)
    sent = len([c for c in world.partner.operations if "send" in c.lower()])
    collected = await collect(world)
    assert collected.succeeded, collected.detail
    assert "the partner's answer" in (collected.result_text or "")
    assert len([c for c in world.partner.operations if "send" in c.lower()]) == sent, "sent a second time"


async def test_another_agent_and_another_person_stay_refused(world: SimpleNamespace) -> None:
    turn = _Turn(world)
    await turn.send()
    await turn.end()
    for stranger in ({"agent_id": world.other}, {"user_id": world.stranger}):
        refused = await collect(world, **stranger)
        assert refused.partner_reason == "continuation_not_owned"
        assert "Do not resend" in (refused.detail or "")


@pytest.mark.parametrize("trigger", [None, "sub_agent"])
async def test_a_turn_still_running_keeps_its_task(world: SimpleNamespace, trigger: str | None) -> None:
    await _Turn(world, await run(world, trigger) if trigger else None).send()
    assert (await collect(world)).partner_reason == "continuation_not_owned"
    other = _Turn(world, await run(world))
    for arguments in ({}, {"message": "one more thing"}, {}):
        refused = await other.call(continue_task_id=TASK, **arguments)
        assert refused["refusal"] == "continuation_not_owned", refused
        assert "Do not resend" in refused["detail"]


async def test_the_caller_s_run_is_never_recorded(world: SimpleNamespace) -> None:
    turn = _Turn(world, await run(world, agent=world.other))
    await turn.send()
    [row] = await rows(world)
    assert row.run_ref is None


@pytest.mark.parametrize("trigger", OWN_RUNS)
async def test_an_answer_during_the_turn_leaves_its_run_running(world: SimpleNamespace, trigger: str) -> None:
    run_id = await run(world, trigger)
    await _Turn(world, run_id).send()
    await partner_answers(world)

    assert await status(world, run_id) == "running"
    async with world.sessions() as db:
        assert (await db.execute(select(func.count()).select_from(OrchestrationExecution))).scalar_one() == 0
    assert world.published == []


@pytest.mark.parametrize("trigger", [None, "sub_agent"])
@pytest.mark.parametrize("collected", [True, False])
async def test_an_answer_during_the_turn_is_announced_only_when_the_turn_did_not_read_it(
    world: SimpleNamespace, trigger: str | None, collected: bool
) -> None:
    run_id = await run(world, trigger) if trigger else None
    turn = _Turn(world, run_id)
    await turn.send()
    await partner_answers(world)
    if collected:
        answer = await turn.call(continue_task_id=TASK)
        assert answer["status"] == "completed", answer
    assert world.published == []
    await turn.end()
    assert len(world.published) == (0 if collected else 1)


async def test_a_turn_resumed_on_another_worker_still_settles_its_task(world: SimpleNamespace) -> None:
    run_id = await run(world)
    cut = _Turn(world, run_id)
    await cut.send()
    await cut.end(error=worker_shutdown.TurnWoundDown())
    [row] = await rows(world)
    assert (row.turn_ended_at, row.cancel_pending_at) == (None, None)

    await partner_answers(world)
    resumed = _Turn(world, run_id)
    answer = await resumed.call(continue_task_id=TASK)
    assert answer["status"] == "completed", answer
    await resumed.end()
    assert world.published == []


@pytest.mark.parametrize("how", ["failed", "raised", "stopped", "run_cancelled"])
async def test_a_stopped_or_failed_turn_cancels_its_task_and_announces_nothing(
    world: SimpleNamespace, how: str
) -> None:
    run_id = await run(world) if how == "run_cancelled" else None
    turn = _Turn(world, run_id)
    await turn.send()
    event = asyncio.Event()
    if how == "stopped":
        event.set()
    if run_id:
        await status(world, run_id, "cancelled")
    await turn.end(error=RuntimeError("x") if how == "raised" else None, failed=how == "failed", cancel_event=event)
    await delegation.drain_background_a2a()

    [row] = await rows(world)
    assert row.outcome == OUTCOME_CANCELLED
    assert any("cancel" in c.lower() for c in world.partner.operations)
    assert world.published == []


async def test_a_lost_lease_is_a_cut_not_a_stop(world: SimpleNamespace) -> None:
    turn = _Turn(world, await run(world))
    await turn.send()
    event = asyncio.Event()
    event.set()
    await turn.end(cancel_event=event)
    [row] = await rows(world)
    assert (row.turn_ended_at, row.cancel_pending_at, row.outcome) == (None, None, None)


async def test_an_external_cancel_reaches_the_partner_task(world: SimpleNamespace) -> None:
    from app.a2a.tasks import cascade_cancel

    run_id = await run(world, "a2a_external")
    await _Turn(world, run_id).send()
    async with world.sessions() as db:
        cancelled = await cascade_cancel(db, [run_id])
        await db.commit()
    [row] = await rows(world)
    assert row.cancel_pending_at is not None
    delegation.spawn_run_cancel(cancelled)
    await delegation.drain_background_a2a()
    [row] = await rows(world)
    assert row.outcome == OUTCOME_CANCELLED
