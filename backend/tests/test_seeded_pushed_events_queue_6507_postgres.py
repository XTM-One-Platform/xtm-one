# SPDX-License-Identifier: Apache-2.0

"""#6507: a pushed event that finds a built-in one-at-a-time assignment busy is queued, never skipped.

Against real PostgreSQL, through the receivers' own two calls (``trigger_assignment`` with the overlap
guard, then ``queue_busy_pushed_event``) and the drain, with ``INTEGRATION_EVENT_QUEUE_ENABLED`` off.
Same scratch-database recipe as ``test_assignment_queue_drain_postgres.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents.opencti_pir_desk import PIR_DESK_ASSIGNMENTS
from app.core.config import settings
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.orchestration import OrchestrationExecution
from app.models.user import User
from app.services import assignment_engine as ae
from app.services import event_coalescing
from app.services.assignment_dispatch import seeded_trigger_config
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_SEED = next(data for data in PIR_DESK_ASSIGNMENTS if data["name"] == "PIR match created")


@pytest.fixture
def _suppressed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """AI on, no wake publish, the event queue off; the run events raised."""
    from app.services import agentic_gate

    raised: list[str] = []

    async def _no_refusal(_db: object) -> None:
        return None

    async def _ai_on(_assignment: object) -> None:
        return None

    async def _no_wake() -> None:
        return None

    async def _publish(_run: object, name: str, **_kwargs: object) -> None:
        raised.append(name)

    monkeypatch.setattr(agentic_gate, "agentic_refusal", _no_refusal)
    monkeypatch.setattr(ae, "_refuse_if_ai_disabled", _ai_on)
    monkeypatch.setattr(ae, "_wake_reconciler", _no_wake)
    monkeypatch.setattr(ae, "publish_run_event", _publish)
    monkeypatch.setattr(settings, "integration_event_queue_enabled", False)
    monkeypatch.setattr(settings, "assignment_queue_enabled", True)
    return raised


async def _seed(db: Any, *, builtin: bool = True) -> uuid.UUID:
    async with db.sessions() as session:
        user = User(
            id=uuid.uuid4(), email=f"pir-{uuid.uuid4().hex[:8]}@test.local", full_name="Pir", hashed_password="x"
        )
        session.add(user)
        await session.flush()
        agent = Agent(
            id=uuid.uuid4(),
            name="PIR desk",
            slug=_SEED["agent_slug"] if builtin else "my-desk",
            is_builtin=builtin,
            user_id=user.id,
        )
        session.add(agent)
        await session.flush()
        assignment = Assignment(
            id=uuid.uuid4(),
            agent_id=agent.id,
            user_id=user.id,
            name=_SEED["name"],
            trigger_type="integration_event",
            prompt="p",
            enabled=True,
            trigger_config=seeded_trigger_config("integration_event", _SEED["trigger_config"]),
        )
        session.add(assignment)
        await session.commit()
        return assignment.id


def _event(entity: str, *, kind: str = "create", name: str = "v1") -> dict[str, Any]:
    return {
        "type": kind,
        "data": {"id": entity, "name": name},
        "_opencti_event": {"event_type": kind, "entity_name": name, "stix_id": entity},
    }


async def _push(db: Any, assignment_id: uuid.UUID, payload: dict[str, Any]) -> str | None:
    async with db.sessions() as session:
        assignment = await session.get(Assignment, assignment_id)
        agent = await session.get(Agent, assignment.agent_id)
        context = {
            "type": "webhook",
            "scope": "integration",
            "provider": "opencti",
            "integration_id": "i1",
            "body": payload,
        }
        run_id = await ae.trigger_assignment(
            assignment=assignment,
            agent=agent,
            payload=payload,
            db=session,
            trigger_context=context,
            skip_if_active=True,
        )
        if run_id is None:
            run_id = await ae.queue_busy_pushed_event(assignment, agent, payload, db=session, trigger_context=context)
        return run_id


async def _runs(db: Any) -> list[AssignmentRun]:
    async with db.sessions() as session:
        return list((await session.execute(select(AssignmentRun).order_by(AssignmentRun.created_at))).scalars())


def _payload(run: AssignmentRun) -> dict[str, Any]:
    assert run.trigger_payload is not None
    return run.trigger_payload


def _context(run: AssignmentRun) -> dict[str, Any]:
    assert run.trigger_context is not None
    return run.trigger_context


async def _set(db: Any, run_id: Any, **values: Any) -> None:
    async with db.sessions() as session:
        run = await session.get(AssignmentRun, uuid.UUID(str(run_id)))
        for name, value in values.items():
            setattr(run, name, value)
        await session.commit()


async def _start(db: Any, run_id: Any) -> None:
    await _set(db, run_id, status="running", started_at=datetime.now(UTC))


async def _finish(db: Any, run_id: uuid.UUID) -> None:
    """The run ends, and with it the execution the drain counts against its capacity."""
    await _set(db, run_id, status="completed")
    async with db.sessions() as session:
        execution = (
            await session.execute(
                select(OrchestrationExecution).where(OrchestrationExecution.dedup_key == f"assignment_run:{run_id}")
            )
        ).scalar_one()
        execution.state = "completed"
        await session.commit()


async def test_a_burst_on_a_seeded_assignment_queues_every_event_and_runs_them_one_at_a_time(
    _suppressed: list[str],
) -> None:
    """Thirty entities behind a started run: more than the queue's depth cap, none lost, one in flight."""
    async with scratch_database("seeded_push", tables=ALL_TABLES, extensions=("vector",)) as db:
        assignment_id = await _seed(db)
        await _start(db, await _push(db, assignment_id, _event("vulnerability--0")))

        for index in range(1, 31):
            assert await _push(db, assignment_id, _event(f"vulnerability--{index}")) is not None

        runs = await _runs(db)
        assert [run.status for run in runs] == ["running"] + [ae.QUEUED_RUN_STATUS] * 30
        assert _suppressed == []
        assert settings.assignment_queue_max_depth < 30

        # However long they wait: an hour-old backlog is promoted in full.
        for run in runs[1:]:
            await _set(db, run.id, created_at=run.created_at - timedelta(hours=1))
        finished: list[str] = []
        while True:
            in_flight = [run for run in await _runs(db) if run.status in ae.ACTIVE_RUN_STATUSES]
            assert len(in_flight) <= 1, "never more than one run in flight"
            if not in_flight:
                break
            assert await ae.drain_assignment_queues() == 0, "nothing starts beside the run in flight"
            finished.append(_payload(in_flight[0])["data"]["id"])
            await _finish(db, in_flight[0].id)
            await ae.drain_assignment_queues()

        assert sorted(finished) == sorted(f"vulnerability--{index}" for index in range(31))
        assert {run.status for run in await _runs(db)} == {"completed"}


async def test_two_updates_of_one_entity_are_one_waiting_run_with_the_latest_payload(_suppressed: list[str]) -> None:
    async with scratch_database("seeded_push", tables=ALL_TABLES, extensions=("vector",)) as db:
        assignment_id = await _seed(db)
        await _start(db, await _push(db, assignment_id, _event("report--a")))

        first = await _push(db, assignment_id, _event("report--b", kind="update", name="v1"))
        second = await _push(db, assignment_id, _event("report--b", kind="update", name="v2"))
        other = await _push(db, assignment_id, _event("report--c"))
        # The entity of the run already started: that run read the old state, so it runs again.
        again = await _push(db, assignment_id, _event("report--a", kind="update", name="v2"))

        assert first == second
        assert len({first, other, again}) == 3
        waiting = {str(run.id): run for run in await _runs(db) if run.status == ae.QUEUED_RUN_STATUS}
        assert set(waiting) == {first, other, again}
        assert waiting[str(first)].trigger_payload == _event("report--b", kind="update", name="v2")
        context = _context(waiting[str(first)])
        assert context["body"]["data"]["name"] == "v2"
        assert context[ae.QUEUE_ORIGIN_KEY] == ae.INTEGRATION_EVENT_QUEUE_ORIGIN
        assert _suppressed == []


async def test_a_run_no_worker_started_takes_the_update_but_a_handed_back_one_does_not(_suppressed: list[str]) -> None:
    from app.services.background_checkpoint import HANDED_BACK_KEY

    async with scratch_database("seeded_push", tables=ALL_TABLES, extensions=("vector",)) as db:
        assignment_id = await _seed(db)
        first = await _push(db, assignment_id, _event("report--a"))
        assert await _push(db, assignment_id, _event("report--a", kind="update", name="v2")) == first
        (run,) = await _runs(db)
        assert run.status == "pending" and _payload(run)["data"]["name"] == "v2"

        # Its checkpoint already read v2: v3 must not vanish into it.
        await _set(db, first, trigger_context={**_context(run), HANDED_BACK_KEY: {"attempt": 1}})
        later = await _push(db, assignment_id, _event("report--a", kind="update", name="v3"))
        assert later != first
        assert [_payload(run)["data"]["name"] for run in await _runs(db)] == ["v2", "v3"]


async def test_an_assignment_a_user_created_keeps_the_setting(_suppressed: list[str]) -> None:
    """The same name and trigger on an agent that is not built in: skipped, recorded, re-runnable."""
    async with scratch_database("seeded_push", tables=ALL_TABLES, extensions=("vector",)) as db:
        assignment_id = await _seed(db, builtin=False)
        await _start(db, await _push(db, assignment_id, _event("report--a")))

        assert await _push(db, assignment_id, _event("report--b")) is None

        _running, skipped = await _runs(db)
        assert (skipped.status, skipped.stop_reason) == ("skipped", ae.OVERLAP_SUPPRESSED_STOP_REASON)
        assert ae.is_lost_run(skipped)
        assert event_coalescing.ENTITY_CONTEXT_KEY not in _context(skipped)
        assert _suppressed == ["run.suppressed"]
