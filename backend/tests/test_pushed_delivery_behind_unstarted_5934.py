# SPDX-License-Identifier: Apache-2.0

"""#5934: a pushed delivery the overlap guard skips is never dropped silently.

* a second webhook behind a run that no worker has started yet (``pending``, ``delayed``) is queued
  behind it, whatever ``INTEGRATION_EVENT_QUEUE_ENABLED`` says;
* a delivery while a run is actually running keeps the assignment's overlap setting: with the event
  queue off it is not queued, and it is recorded as a ``skipped`` run with its payload, listed with the
  lost runs of Platform Health (Re-run) and announced by ``run.suppressed``;
* a refusal for another reason (quota) records nothing more.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.services import assignment_engine as ae
from app.services import lost_runs, platform_events


@pytest.fixture(autouse=True)
def _ai_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.agentic_gate_stub import stub_agentic_gate

    async def _never_refuse(_assignment: Any) -> bool:
        return False

    monkeypatch.setattr(ae, "_refuse_if_ai_disabled", _never_refuse)
    stub_agentic_gate(monkeypatch)


class _Result:
    def scalar_one_or_none(self) -> None:
        return None

    def scalar(self) -> None:
        return None

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return []


class _Session:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, *_a: Any, **_k: Any) -> _Result:
        return _Result()

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _assignment() -> tuple[Assignment, Agent]:
    agent = Agent(id=uuid.uuid4(), name="Simulation consumer", enabled=True)
    assignment = Assignment(
        id=uuid.uuid4(),
        agent_id=agent.id,
        name="Simulation finished",
        trigger_type="webhook",
        trigger_config={},
        prompt="Read the simulation result",
        enabled=True,
        is_company_managed=True,
    )
    return assignment, agent


def _patch(
    monkeypatch: pytest.MonkeyPatch, *, active: int, started: int, queue_enabled: bool = False
) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"executions": [], "events": []}

    async def _usage(_db: Any, _assignment_id: Any) -> ae._SlotUsage:
        return ae._SlotUsage(active=active, busy_keys=frozenset(), waiting=active - started)

    async def _depth(_db: Any, _assignment_id: Any) -> int:
        return 0

    async def _create_execution(_db: Any, **kwargs: Any) -> Any:
        seen["executions"].append(kwargs)
        return SimpleNamespace(id=uuid.uuid4())

    async def _wake() -> None:
        return None

    async def _publish(run: Any, name: str, *, reason: str, error: str | None = None) -> None:
        seen["events"].append((name, reason, run))

    monkeypatch.setattr(ae, "_slot_usage", _usage)
    monkeypatch.setattr(ae, "count_queued_runs", _depth)
    monkeypatch.setattr(ae, "create_execution", _create_execution)
    monkeypatch.setattr(ae, "notify_orchestration_wake", _wake)
    monkeypatch.setattr(ae, "publish_run_event", _publish)
    monkeypatch.setattr(settings, "assignment_max_concurrent_runs", 1)
    monkeypatch.setattr(settings, "integration_event_queue_enabled", queue_enabled)
    return seen


PAYLOAD = {"event": "simulation.finished", "simulation_id": "sim-2"}


async def test_a_second_webhook_behind_a_queued_not_started_run_is_queued_behind_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assignment, agent = _assignment()
    seen = _patch(monkeypatch, active=1, started=0)
    session: Any = _Session()

    run_id = await ae.queue_busy_pushed_event(
        assignment, agent, PAYLOAD, db=session, trigger_context={"type": "webhook"}
    )

    assert run_id is not None
    (run,) = session.added
    assert run.status == ae.QUEUED_RUN_STATUS
    assert run.trigger_payload == PAYLOAD
    assert run.trigger_context[ae.QUEUE_ORIGIN_KEY] == ae.INTEGRATION_EVENT_QUEUE_ORIGIN
    assert seen["executions"] == [] and seen["events"] == []


async def test_a_webhook_while_a_run_is_running_keeps_the_overlap_setting_and_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assignment, agent = _assignment()
    seen = _patch(monkeypatch, active=1, started=1)
    session: Any = _Session()

    run_id = await ae.queue_busy_pushed_event(
        assignment, agent, PAYLOAD, db=session, trigger_context={"type": "webhook", "dedup_key": "k"}
    )

    assert run_id is None  # the overlap setting stands: nothing runs, nothing is queued
    (record,) = session.added
    assert record.status == "skipped"
    assert record.stop_reason == ae.OVERLAP_SUPPRESSED_STOP_REASON
    assert record.trigger_payload == PAYLOAD
    assert record.trigger_context == {"type": "webhook"}
    assert record.completed_at is not None
    assert seen["executions"] == []
    assert [(name, reason) for name, reason, _run in seen["events"]] == [("run.suppressed", "suppressed")]
    assert ae.is_lost_run(record)


async def test_with_the_event_queue_on_a_webhook_behind_a_running_run_is_queued_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assignment, agent = _assignment()
    seen = _patch(monkeypatch, active=1, started=1, queue_enabled=True)
    session: Any = _Session()

    run_id = await ae.queue_busy_pushed_event(
        assignment, agent, PAYLOAD, db=session, trigger_context={"type": "webhook"}
    )

    assert run_id is not None
    assert [run.status for run in session.added] == [ae.QUEUED_RUN_STATUS]
    assert seen["events"] == []


async def test_a_free_slot_still_starts_the_delivery_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    assignment, agent = _assignment()
    assignment.trigger_config = {"max_concurrent_runs": 2}
    seen = _patch(monkeypatch, active=1, started=0)
    session: Any = _Session()

    run_id = await ae.queue_busy_pushed_event(
        assignment, agent, PAYLOAD, db=session, trigger_context={"type": "webhook"}
    )

    assert run_id is not None
    assert session.added[0].status == "pending"
    assert len(seen["executions"]) == 1


async def test_a_quota_refusal_records_no_suppressed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    assignment, agent = _assignment()
    seen = _patch(monkeypatch, active=1, started=1)

    async def _quota(*_a: Any, **_k: Any) -> ae.QueuedTriggerResult:
        return ae.QueuedTriggerResult(status="dropped", reason=ae.QUOTA_DROP_REASON)

    monkeypatch.setattr(ae, "queue_busy_integration_event", _quota)
    session: Any = _Session()
    assert await ae.queue_busy_pushed_event(assignment, agent, PAYLOAD, db=session) is None
    assert session.added == [] and seen["events"] == []


async def test_the_waiting_count_reads_pending_and_delayed_only() -> None:
    class _Rows:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        async def execute(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(all=lambda: self._rows)

    rows = [("pending", None, "webhook", False), ("delayed", None, "webhook", False)]
    usage = await ae._slot_usage(_Rows(rows), uuid.uuid4())  # type: ignore[arg-type]
    assert (usage.active, usage.waiting) == (2, 2)
    rows.append(("running", None, "webhook", False))
    usage = await ae._slot_usage(_Rows(rows), uuid.uuid4())  # type: ignore[arg-type]
    assert (usage.active, usage.waiting) == (3, 2)


def test_a_suppressed_delivery_is_listed_as_lost_with_its_cause() -> None:
    run = SimpleNamespace(
        stop_reason=ae.OVERLAP_SUPPRESSED_STOP_REASON, trigger_context={"type": "webhook"}, trigger_payload={}
    )
    assert ae.is_lost_run(run)
    assert lost_runs._cause(run, run.trigger_context, "lost_to_restarts", ae.OVERLAP_SUPPRESSED_STOP_REASON) == (
        "overlap_suppressed"
    )
    run.trigger_context["requeued_as"] = "r2"  # re-run once from Platform Health
    assert not ae.is_lost_run(run)


def test_run_suppressed_is_a_catalog_event() -> None:
    assert "run.suppressed" in platform_events.PLATFORM_EVENTS
