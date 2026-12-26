"""A consult cut by a rollout hands over the partner tasks it had started (#6768).

The consulted turn has neither a run nor a conversation on its delegations, so once it was
cut nothing named the partner task, no later run was allowed to collect it, and its answer
was dropped. These run against PostgreSQL: what the ownership rule lets through is decided
by running its WHERE clause.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.a2a.client import callbacks, delegation
from app.a2a.client.delegation import CallingRun
from app.models.a2a import A2ADelegation
from app.models.work_item import WorkItem
from app.services import consult_watchdog as cw
from app.services import platform_events
from app.services.consult_partner_tasks import ConsultPartnerTasks
from tests.a2a_client_stubs import SlowPartnerTask, client_for, settings_row
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_TASK = "partner-task-1"
_HTTP_CLIENT = httpx.AsyncClient


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    """A person, a caller, a peer with an inbox, another agent, and one partner."""
    from app.models.agent import Agent
    from app.models.integration import Integration
    from app.models.user import User
    from tests.a2a_chat_gate import stub_chat_gate

    stub_chat_gate(monkeypatch)
    monkeypatch.setattr(delegation, "verdict_is_stale", lambda _s: False)

    async def _headers(_integration: object, _content: object) -> dict[str, str]:
        return {"Authorization": "Bearer minted"}

    async def _has_inbox(**_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(delegation, "outbound_headers", _headers)
    monkeypatch.setattr(cw, "_peer_has_inbox", _has_inbox)

    async with (
        scratch_database("a2aconsultcut", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        users = [
            User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@test.local", full_name="T", hashed_password="x")
            for _ in range(2)
        ]
        session.add_all(users)
        await session.flush()
        agents = [Agent(id=uuid.uuid4(), name=name, user_id=users[0].id) for name in ("Caller", "Peer", "Other")]
        partner = Integration(id=uuid.uuid4(), provider="oauth_a2a", name="partner", user_id=users[0].id)
        session.add_all([*agents, partner])
        await session.commit()
        session.expunge(partner)
        yield SimpleNamespace(
            sessions=db.sessions,
            user=users[0].id,
            stranger=users[1].id,
            caller=agents[0].id,
            peer=agents[1].id,
            other=agents[2].id,
            partner=partner,
        )


async def _cut_consult(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    *,
    question: str = "What does the partner say?",
    task_id: str = _TASK,
    partner: SlowPartnerTask | None = None,
    message: str = "analyse this",
    continue_task_id: str | None = None,
) -> str | None:
    """The peer delegates, waits for the partner, and a rollout stops it there."""
    partner = partner or SlowPartnerTask(task_id=task_id)
    # A second consult in one test: the stub subclasses the real client, not the first stub.
    monkeypatch.setattr(httpx, "AsyncClient", _HTTP_CLIENT)
    monkeypatch.setattr(httpx, "AsyncClient", client_for(partner.handler))
    tasks = ConsultPartnerTasks()
    target = settings_row()
    calling = CallingRun(agent_id=world.peer, user_id=world.user, agent_name="Peer", partner_tasks=tasks)

    async def consulted_turn() -> None:
        send = tasks.begin(
            calling=calling, integration=world.partner, target=target, partner="Partner", submits=bool(message)
        )
        async with world.sessions() as db:
            await delegation.delegate(
                db,
                world.partner,
                target,
                message=message,
                continue_task_id=continue_task_id,
                calling=calling,
                track=send,
            )

    with pytest.raises(cw.ConsultCutError):
        await asyncio.wait_for(
            cw.run_watched(
                consulted_turn(),
                cw.ConsultWatchdog(),
                child_run_id=None,
                poll_seconds=0.01,
                cut_check=lambda: "stopping" if tasks.pending() and tasks.pending()[0].task_id else None,
                partner_tasks=tasks,
            ),
            timeout=30,
        )
    return await cw.durable_consult_after_cut(
        user_id=str(world.user),
        caller_agent_id=str(world.caller),
        caller_name="Caller",
        caller_is_company_managed=False,
        target_id=str(world.peer),
        target_name="Peer",
        question=question,
        cuts=1,
        partner_tasks=tasks,
    )


async def _asks(world: SimpleNamespace) -> list[WorkItem]:
    async with world.sessions() as db:
        rows = await db.execute(select(WorkItem).where(WorkItem.owner_agent_id == world.peer))
        return list(rows.scalars().all())


async def _rows(world: SimpleNamespace, task_id: str = _TASK) -> list[A2ADelegation]:
    async with world.sessions() as db:
        rows = await db.execute(select(A2ADelegation).where(A2ADelegation.partner_task_id == task_id))
        return list(rows.scalars().all())


async def _may(world: SimpleNamespace, **calling: Any) -> bool:
    fields: dict[str, Any] = {"agent_id": world.peer, "user_id": world.user, "run_ref": uuid.uuid4(), **calling}
    async with world.sessions() as db:
        return await delegation._may_continue(db, world.partner, None, CallingRun(**fields), _TASK)


async def test_the_ask_names_the_task_and_only_its_run_may_collect_it(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = await _cut_consult(world, monkeypatch)

    [ask] = await _asks(world)
    assert text is not None and str(ask.id) in text
    assert f'"{_TASK}"' in (ask.description or "")
    assert "continue_task_id" in (ask.description or "")
    [row] = await _rows(world)
    assert row.work_item_ref == ask.id
    assert row.outcome is None, "the cut concluded a task the partner still runs"

    assert await _may(world, work_item_ref=ask.id)
    assert not await _may(world), "a run of the peer with no work item"
    assert not await _may(world, work_item_ref=uuid.uuid4()), "a run of another work item"
    assert not await _may(world, work_item_ref=ask.id, agent_id=world.other), "another agent"
    assert not await _may(world, work_item_ref=ask.id, user_id=world.stranger), "another person"


async def test_the_run_of_the_ask_collects_the_answer_without_sending_again(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    partner = SlowPartnerTask(task_id=_TASK)
    await _cut_consult(world, monkeypatch, partner=partner)
    [ask] = await _asks(world)
    send_method = partner.calls[0]
    partner.finish("the partner's answer")

    async with world.sessions() as db:
        result = await delegation.delegate(
            db,
            world.partner,
            settings_row(),
            continue_task_id=_TASK,
            calling=CallingRun(agent_id=world.peer, user_id=world.user, work_item_ref=ask.id),
        )
        await db.commit()

    assert result.succeeded, result.detail
    assert "the partner's answer" in (result.result_text or "")
    assert partner.calls.count(send_method) == 1, "the work was sent a second time"


async def test_the_partner_s_answer_raises_the_completion_event(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _cut_consult(world, monkeypatch)
    [ask] = await _asks(world)
    [row] = await _rows(world)
    published: list[tuple[str, dict[str, Any]]] = []

    async def _publish(name: str, data: dict[str, Any], **_kwargs: object) -> None:
        published.append((name, data))

    monkeypatch.setattr(platform_events, "publish", _publish)
    result = SimpleNamespace(
        succeeded=True, still_running=False, result_text="the answer", outcome="completed", detail=None
    )
    async with world.sessions() as db:
        await callbacks._resume_caller(db, row, result, partner_name="Partner")

    [(name, data)] = published
    assert name == platform_events.A2A_DELEGATION_COMPLETED
    assert data["work_item_id"] == str(ask.id)
    assert data["partner_task_id"] == _TASK
    assert data["agent_id"] == str(world.peer)
    assert data["run_id"] is None


async def test_a_consult_that_was_not_cut_raises_nothing(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    published: list[object] = []

    async def _publish(*args: object, **_kwargs: object) -> None:
        published.append(args)

    monkeypatch.setattr(platform_events, "publish", _publish)
    async with world.sessions() as db:
        row = A2ADelegation(
            id=uuid.uuid4(),
            integration_id=world.partner.id,
            agent_id=world.peer,
            user_id=world.user,
            partner_task_id=_TASK,
            protocol_version="1.0",
            signature_state="unsigned",
            submitted_at=datetime.now(UTC),
        )
        db.add(row)
        await db.commit()
        result = SimpleNamespace(succeeded=True, still_running=False, result_text="x", outcome="completed", detail=None)
        await callbacks._resume_caller(db, row, result, partner_name="Partner")
    assert published == []
    assert not await _may(world)


@pytest.mark.parametrize("question", ["What does the partner say?", "The same thing, in other words"])
async def test_a_second_cut_names_its_task_on_the_open_ask(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    """The open ask is reused, by its key or as the reworded twin, and still names the new task."""
    await _cut_consult(world, monkeypatch)
    await _cut_consult(world, monkeypatch, question=question, task_id="partner-task-2")

    [ask] = await _asks(world)
    assert f'"{_TASK}"' in (ask.description or "")
    assert '"partner-task-2"' in (ask.description or "")
    [second] = await _rows(world, "partner-task-2")
    assert second.work_item_ref == ask.id


async def test_the_item_can_wait_for_the_task_it_was_given(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.work_item_a2a_refs import refuse_unknown_a2a_tasks

    await _cut_consult(world, monkeypatch)
    async with world.sessions() as db:
        await refuse_unknown_a2a_tasks(db, world.user, [{"kind": "a2a_task", "task": _TASK}])
