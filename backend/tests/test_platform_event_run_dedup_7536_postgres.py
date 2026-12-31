"""One platform event delivered twice at the same moment starts one run (#7536), against real PostgreSQL.

``platform_events._deliver`` asks for a run already carrying the event's dedup
key before the assignment lock, so two deliveries at the same moment both read
"none". The engine asks again under the lock. Both deliveries are held here
right after that first read, which is the moment two platform processes meet.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.user import User
from app.services import assignment_engine as ae
from app.services import platform_events as pe
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

EVENT = "ctem_case.validation_finished"
CASE = str(uuid.UUID(int=7))


@pytest.fixture(autouse=True)
def _engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """AI on, no orchestration execution: the run rows are what is asserted."""
    from app.services import agentic_gate

    async def _no_refusal(_db: Any) -> None:
        return None

    async def _schedule(db: Any, _assignment: Any, _agent: Any, run: Any, **_kw: Any) -> None:
        run.status = "pending"
        await db.commit()

    monkeypatch.setattr(agentic_gate, "agentic_refusal", _no_refusal)
    monkeypatch.setattr(ae, "_schedule_run_execution", _schedule)


async def _seed(session: Any, *, once: bool = False, busy: bool = False) -> tuple[pe.Subscription, Assignment, Agent]:
    user = User(id=uuid.uuid4(), email=f"pe-{uuid.uuid4().hex[:8]}@test.local", full_name="PE", hashed_password="x")
    session.add(user)
    await session.flush()
    agent = Agent(id=uuid.uuid4(), name="Case desk", user_id=user.id)
    session.add(agent)
    await session.flush()
    row = Assignment(
        id=uuid.uuid4(),
        agent_id=agent.id,
        user_id=user.id,
        name="Case results",
        trigger_type=pe.TRIGGER_TYPE,
        prompt="p",
        trigger_config={"event": EVENT, **({pe.ONCE_KEY: True} if once else {})},
    )
    session.add(row)
    await session.flush()
    if busy:
        session.add(
            AssignmentRun(
                assignment_id=row.id,
                agent_id=agent.id,
                user_id=user.id,
                status="running",
                trigger_context={"type": pe.CONTEXT_TYPE, "ordering_key": f"ctem_case:{CASE}", "dedup_key": "other"},
            )
        )
    await session.commit()
    sub = pe.Subscription(
        assignment_id=row.id,
        agent_id=agent.id,
        events=(EVENT,),
        filter={},
        scope_all=False,
        user_id=user.id,
        run_as_user_id=None,
        once=once,
        fleet_agent_ids=frozenset(),
    )
    return sub, row, agent


def _meet_after_the_first_check(monkeypatch: pytest.MonkeyPatch, deliveries: int) -> None:
    """Hold each delivery after its unlocked check until all of them made it."""
    real = ae.duplicate_event_run
    barrier = asyncio.Barrier(deliveries)
    checked: set[Any] = set()

    async def _check(db: Any, *args: Any, **kwargs: Any) -> Any:
        found = await real(db, *args, **kwargs)
        task = asyncio.current_task()
        if task not in checked:
            checked.add(task)
            await barrier.wait()
        return found

    monkeypatch.setattr(ae, "duplicate_event_run", _check)


async def _deliver_together(
    db: Any, monkeypatch: pytest.MonkeyPatch, event_ids: list[str], *, once: bool = False, busy: bool = False
) -> tuple[list[str], list[AssignmentRun]]:
    monkeypatch.setattr("app.core.database.async_session", db.sessions)
    async with db.sessions() as session:
        sub, row, agent = await _seed(session, once=once, busy=busy)
    _meet_after_the_first_check(monkeypatch, len(event_ids))
    outcomes = await asyncio.gather(
        *(
            pe._deliver(EVENT, {"event_id": eid, "object_type": "ctem_case", "object_id": CASE}, sub, row, agent)
            for eid in event_ids
        )
    )
    async with db.sessions() as session:
        runs = (
            await session.execute(
                select(AssignmentRun).where(AssignmentRun.status != "running").order_by(AssignmentRun.created_at)
            )
        ).scalars()
        return sorted(outcomes), list(runs)


@pytest.mark.parametrize(("busy", "started"), [(False, "pending"), (True, "queued")])
async def test_two_deliveries_of_one_event_at_the_same_moment_create_one_run(
    monkeypatch: pytest.MonkeyPatch, busy: bool, started: str
) -> None:
    async with scratch_database("pe_dedup", tables=ALL_TABLES, extensions=("vector",)) as db:
        outcomes, runs = await _deliver_together(db, monkeypatch, ["e1", "e1"], busy=busy)
        assert [run.status for run in runs] == [started]
        verb = "queued" if busy else "ok"
        assert outcomes == [f"duplicate of run {runs[0].id}", f"{verb} run {runs[0].id}"]


async def test_two_events_about_one_case_at_the_same_moment_create_two_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    async with scratch_database("pe_dedup", tables=ALL_TABLES, extensions=("vector",)) as db:
        _outcomes, runs = await _deliver_together(db, monkeypatch, ["e1", "e2"])
        assert sorted(run.trigger_context["event_id"] for run in runs) == ["e1", "e2"]
        assert {run.status for run in runs} == {"pending", "queued"}, "one case, one run at a time"


async def test_a_one_off_watch_still_starts_one_run_and_ends_fired(monkeypatch: pytest.MonkeyPatch) -> None:
    async with scratch_database("pe_dedup", tables=ALL_TABLES, extensions=("vector",)) as db:
        outcomes, runs = await _deliver_together(db, monkeypatch, ["e1", "e1"], once=True)
        assert outcomes == [f"ok run {runs[0].id}", "watch already fired or changed"] and len(runs) == 1
        async with db.sessions() as session:
            config = (await session.execute(select(Assignment.trigger_config))).scalar_one()
        assert config[pe.FIRED_EVENT_KEY] == "e1"


async def test_a_failed_run_leaves_the_event_to_its_next_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    async with scratch_database("pe_dedup", tables=ALL_TABLES, extensions=("vector",)) as db:
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        async with db.sessions() as session:
            sub, row, agent = await _seed(session)
        payload = {"event_id": "e1", "object_type": "ctem_case", "object_id": CASE}
        await pe._deliver(EVENT, payload, sub, row, agent)
        async with db.sessions() as session:
            first = (await session.execute(select(AssignmentRun))).scalar_one()
            first.status = "failed"
            await session.commit()
        assert (await pe._deliver(EVENT, payload, sub, row, agent)).startswith("ok run ")
