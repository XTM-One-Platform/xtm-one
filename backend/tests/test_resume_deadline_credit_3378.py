"""A run resumed after worker restarts keeps its deadline for its work (#3378). Synthetic rows only.

* a take-back on its worker's word gives the gap since the worker's last heartbeat back to the
  execution's deadline, capped at one more budget, never twice for the same stop, and never for a
  loss without a word;
* a run that worked in earlier attempts and then meets its deadline says so: the resumes, the tool
  calls, the time given back; never "before any model output" nor "before it could run";
* a first attempt that starts with no time left keeps its own words;
* the ``run.failed`` event tells a run lost to restarts after work from one that never ran;
* such a run is queued once more with a fresh budget, never twice;
* three graceful stops at about 16, 21 and 34 minutes into a 3120 s budget leave the deadline past
  start + 3120 s by the gaps, and four stops on a 255 s workload never exhaust it;
* a row taken back on its worker's word whose deadline passes while it waits for a claim gets its
  gap back from the deadline sweep instead of a dead-letter, and the claim credits only the rest;
* a background task waiting to run again when its parent run ended is cancelled, and one claimed
  after its parent failed is cancelled instead of run, its linked run ended with it.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import assignment_run_resume as resume
from app.services import orchestration_engine as engine
from app.services import platform_events as pe
from app.services.background_checkpoint import COMPLETED_CALLS_KEY, HANDED_BACK_KEY, RESUMES_KEY
from app.services.orchestration_adapters import sub_agent as adapter

BUDGET = 3120.0


def _execution(start: datetime, *, heard: datetime | None = None, word: bool = True) -> SimpleNamespace:
    payload: dict = {engine.START_BUDGET_PAYLOAD_KEY: BUDGET, engine.STARTED_AT_PAYLOAD_KEY: start.isoformat()}
    if heard is not None:
        payload[engine.LEASE_EXPIRY_PAYLOAD_KEY] = {"last_heartbeat_at": heard.isoformat(), "owner_record": {}}
    return SimpleNamespace(
        id=uuid.uuid4(),
        state="running",
        lease_owner="worker-b",
        deadline_at=start + timedelta(seconds=BUDGET),
        updated_at=start,
        adapter_state=engine.OWNER_GONE_STATE if heard is not None else None,
        payload=payload,
        _word=word,
    )


def _ctx(monkeypatch, row: SimpleNamespace) -> SimpleNamespace:
    async def locked(_db, _execution_id, **_kwargs):
        return row

    async def flush():
        return None

    async def commit():
        return None

    monkeypatch.setattr(engine, "_locked_get", locked)
    monkeypatch.setattr(adapter, "_taken_back_on_its_word", lambda execution: bool(getattr(execution, "_word", False)))
    return SimpleNamespace(db=SimpleNamespace(flush=flush, commit=commit), worker_id="worker-b")


# -- The gap of a graceful stop is given back -----------------------------------------------------


def test_three_graceful_stops_do_not_leave_the_deadline_at_start_plus_budget(monkeypatch):
    start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    row = _execution(start)
    ctx = _ctx(monkeypatch, row)
    gaps = []
    for minute, gap in ((16, 264), (21, 742), (34, 692)):
        heard = start + timedelta(minutes=minute)
        row.payload[engine.LEASE_EXPIRY_PAYLOAD_KEY] = {"last_heartbeat_at": heard.isoformat()}
        row.adapter_state = engine.OWNER_GONE_STATE
        lost, given = asyncio.run(
            adapter._give_stop_gap_back(
                ctx, row, since=adapter._stop_gap_since(row), now=heard + timedelta(seconds=gap)
            )
        )
        assert lost == pytest.approx(gap) and given == pytest.approx(gap)
        gaps.append(gap)
    assert row.deadline_at == start + timedelta(seconds=BUDGET + sum(gaps))
    assert row.deadline_at > start + timedelta(seconds=BUDGET)


def test_the_same_stop_is_never_credited_twice_and_the_credit_is_capped(monkeypatch):
    start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    heard = start + timedelta(minutes=5)
    row = _execution(start, heard=heard)
    ctx = _ctx(monkeypatch, row)
    since = adapter._stop_gap_since(row)
    assert since == heard
    first = asyncio.run(adapter._give_stop_gap_back(ctx, row, since=since, now=heard + timedelta(seconds=300)))
    assert first[1] == pytest.approx(300)
    # A second claim after a loss before the work started: the same stop, nothing more.
    again = asyncio.run(adapter._give_stop_gap_back(ctx, row, since=since, now=heard + timedelta(seconds=900)))
    assert again == (0.0, 0.0)
    # A stop longer than the budget: capped at one more budget past the deadline it had.
    later = heard + timedelta(hours=1)
    row.payload[engine.LEASE_EXPIRY_PAYLOAD_KEY] = {"last_heartbeat_at": later.isoformat()}
    lost, _given = asyncio.run(
        adapter._give_stop_gap_back(ctx, row, since=adapter._stop_gap_since(row), now=later + timedelta(hours=3))
    )
    assert lost == pytest.approx(3 * 3600)
    assert row.deadline_at == start + timedelta(seconds=2 * BUDGET)


def test_a_loss_without_a_word_is_not_credited(monkeypatch):
    start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    row = _execution(start, heard=start + timedelta(minutes=5), word=False)
    _ctx(monkeypatch, row)
    assert adapter._stop_gap_since(row) is None


# -- A row waiting in the queue past its deadline is not dead-lettered for its worker's stop ------


def _queued(start: datetime, heard: datetime, *, state: str = "stopped") -> SimpleNamespace:
    row = _execution(start)
    row.state = "pending"
    row.lease_owner = None
    row.adapter_state = engine.OWNER_GONE_STATE
    row.payload[engine.LEASE_EXPIRY_PAYLOAD_KEY] = {
        "last_heartbeat_at": heard.isoformat(),
        "owner_record": {"state": state},
    }
    return row


def test_the_sweep_gives_a_queued_row_its_stop_gap_back_instead_of_dead_lettering_it():
    start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    heard = start + timedelta(minutes=50)
    row = _queued(start, heard)
    now = start + timedelta(seconds=BUDGET + 60)  # the deadline passed while it waited for a claim
    assert engine._give_queued_stop_gap_back(row, now) is True
    assert row.deadline_at == start + timedelta(seconds=BUDGET) + (now - heard)
    assert row.deadline_at > now
    assert row.payload[engine.CREDITED_STOP_PAYLOAD_KEY] == heard.isoformat()
    assert row.payload[engine.CREDITED_THROUGH_PAYLOAD_KEY] == now.isoformat()
    # The next sweep credits only the time since this one, and never past one more budget.
    moved = row.deadline_at
    later = now + timedelta(hours=5)
    assert engine._give_queued_stop_gap_back(row, later) is False  # past the cap: the sweep ends it
    assert row.deadline_at == moved
    assert engine._give_queued_stop_gap_back(row, moved + timedelta(seconds=10)) is True
    assert row.deadline_at == moved + (moved + timedelta(seconds=10) - now)
    assert row.deadline_at <= start + timedelta(seconds=2 * BUDGET)


def test_the_sweep_leaves_a_loss_without_a_word_to_the_dead_letter():
    start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    row = _queued(start, start + timedelta(minutes=50), state="running")
    assert engine._give_queued_stop_gap_back(row, start + timedelta(seconds=BUDGET + 60)) is False


def test_the_claim_after_the_sweep_credits_only_the_rest_of_the_gap(monkeypatch):
    start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    heard = start + timedelta(minutes=50)
    row = _queued(start, heard)
    swept = start + timedelta(seconds=BUDGET + 60)
    assert engine._give_queued_stop_gap_back(row, swept)
    after_sweep = row.deadline_at
    row.state, row.lease_owner = "running", "worker-b"
    ctx = _ctx(monkeypatch, row)
    claimed = swept + timedelta(seconds=120)
    lost, given = asyncio.run(adapter._give_stop_gap_back(ctx, row, since=heard, now=claimed))
    assert lost == pytest.approx((claimed - heard).total_seconds())
    assert given == pytest.approx(120)
    assert row.deadline_at == after_sweep + timedelta(seconds=120)
    assert row.payload.get(engine.CREDITED_THROUGH_PAYLOAD_KEY) is None
    # The same stop is then never credited again.
    assert asyncio.run(adapter._give_stop_gap_back(ctx, row, since=heard, now=claimed + timedelta(seconds=60))) == (
        0.0,
        0.0,
    )


def test_four_resumes_on_a_255_s_workload_never_exhaust_the_deadline(monkeypatch):
    """Four rollouts with idle gaps summing past the budget: each gap is given back, so the
    255 s of work always fits in what is left (the run completes instead of failing)."""
    start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    row = _execution(start)
    ctx = _ctx(monkeypatch, row)
    clock = start
    worked = 0.0
    for gap in (900.0, 900.0, 900.0, 900.0):  # 3600 s of gaps, past the 3120 s budget
        clock += timedelta(seconds=60)
        worked += 60.0
        row.payload[engine.LEASE_EXPIRY_PAYLOAD_KEY] = {"last_heartbeat_at": clock.isoformat()}
        clock += timedelta(seconds=gap)
        asyncio.run(adapter._give_stop_gap_back(ctx, row, since=adapter._stop_gap_since(row), now=clock))
        assert engine.runnable_seconds_left(row.deadline_at, now=clock) > 255.0 - worked
    assert not engine.deadline_spent(row.deadline_at, now=clock + timedelta(seconds=255.0 - worked))


# -- The words of a deadline after resumes --------------------------------------------------------


def _resumed_context(*, calls: int = 26, resumes: int = 4) -> dict:
    return {
        RESUMES_KEY: [
            {"attempt": i + 1, "graceful": True, COMPLETED_CALLS_KEY: calls * (i + 1) // resumes}
            for i in range(resumes)
        ],
        resume.RESUME_CREDIT_KEY: {"lost_seconds": 1698.0, "given_seconds": 1698.0, "count": 3},
    }


def test_a_run_that_worked_before_its_resumes_names_them_never_before_any_output():
    deadline = datetime(2026, 12, 1, 21, 0, tzinfo=UTC)
    message = resume.deadline_lost_to_restarts_message(_resumed_context(), deadline)
    assert message is not None
    assert message.startswith(resume.DEADLINE_LOST_TO_RESTARTS)
    assert "4 resume(s)" in message and "26 tool call(s)" in message and "1698 s given back" in message
    assert "Partial work may be staged" in message
    assert "before any model output" not in message
    assert "before it could run" not in message


def test_a_hand_back_not_yet_resumed_counts_as_one_resume():
    context = {HANDED_BACK_KEY: {"attempt": 1, "signal": "SIGTERM", "at": "2026-12-01T20:16:00+00:00"}}
    assert resume.prior_work(context) == (1, 0)
    assert resume.deadline_lost_to_restarts_message(context, None) is not None


def test_a_first_attempt_with_no_time_left_keeps_its_own_words():
    deadline = datetime(2026, 12, 1, 21, 0, tzinfo=UTC)
    assert resume.deadline_lost_to_restarts_message({}, deadline) is None
    assert resume.deadline_lost_to_restarts_message(None, deadline) is None
    assert "timed out before it could run" in engine.deadline_spent_message("Assignment run", deadline)


def test_the_error_class_is_the_engines_deadline_and_says_restarts():
    from app.services.assignment_engine import DeadlineCutTimeoutError, DeadlineLostToRestartsError

    assert issubclass(DeadlineLostToRestartsError, DeadlineCutTimeoutError)
    assert DeadlineLostToRestartsError.run_stop_reason == "deadline"


# -- The run.failed event --------------------------------------------------------------------------


def test_the_failed_event_tells_lost_to_restarts_from_never_ran():
    context = resume.with_lost_to_restarts(_resumed_context())
    record = resume.lost_to_restarts_of(context)
    assert record == {"resumes": 4, "completed_calls": 26}
    lost = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", lost_to_restarts=record)
    assert lost["lost_to_restarts"] is True and lost["partial"] is True
    assert lost["resumes"] == 4 and lost["completed_calls"] == 26
    never = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed")
    assert never["lost_to_restarts"] is False and never["partial"] is False
    assert never["resumes"] == 0 and never["completed_calls"] == 0
    assert "lost_to_restarts" in pe.PLATFORM_EVENTS["run.failed"]["filter_keys"]


# -- Queued once more -------------------------------------------------------------------------------


def test_a_run_lost_to_restarts_is_queued_once_more_never_twice():
    assert resume.may_requeue_after_restarts(_resumed_context())
    assert not resume.may_requeue_after_restarts({})
    again = {**_resumed_context(), resume.REQUEUED_AFTER_RESTARTS_KEY: str(uuid.uuid4())}
    assert not resume.may_requeue_after_restarts(again)
    # The run queued again starts without the resume state, its credit included.
    assert resume.RESUME_CREDIT_KEY in resume.RESUME_STATE_KEYS
    assert resume.without_resume_state(_resumed_context()) == {}


@pytest.mark.asyncio
async def test_requeue_creates_a_fresh_run_with_a_fresh_budget(monkeypatch):
    from app.services import assignment_engine as ae

    created: list[dict] = []
    added: list = []

    async def _create_execution(_db, **kwargs):
        created.append(kwargs)

    async def _false(*_a, **_k):
        return False

    async def _true(*_a, **_k):
        return True

    async def _iterations(*_a, **_k):
        return 10

    async def _flush():
        for row in added:
            if getattr(row, "id", None) is None:
                row.id = uuid.uuid4()

    monkeypatch.setattr(ae, "create_execution", _create_execution)
    monkeypatch.setattr(ae, "is_paused_by_deactivated_owner", _false)
    monkeypatch.setattr(ae, "can_open_continued_run", _true)
    monkeypatch.setattr(ae, "resolve_run_max_iterations", _iterations)
    db = SimpleNamespace(add=added.append, flush=_flush)
    assignment = SimpleNamespace(id=uuid.uuid4(), agent_id=uuid.uuid4(), timeout_seconds=3000, trigger_config={})
    run = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        is_company_managed=True,
        trigger_payload={"event": "webhook"},
        trigger_context={"type": "webhook", **_resumed_context()},
        retry_count=0,
    )
    agent = SimpleNamespace(id=assignment.agent_id, is_builtin=False)
    fresh_id = await ae._requeue_after_restarts(db, assignment, agent, run)
    assert fresh_id is not None and len(created) == 1
    fresh = added[0]
    assert fresh.trigger_payload == {"event": "webhook"}
    assert fresh.trigger_context[resume.REQUEUED_AFTER_RESTARTS_KEY] == str(run.id)
    assert RESUMES_KEY not in fresh.trigger_context and resume.RESUME_CREDIT_KEY not in fresh.trigger_context
    assert created[0]["payload"][engine.START_BUDGET_PAYLOAD_KEY] > 3000
    assert run.trigger_context["requeued_as"] == fresh_id
    assert resume.lost_to_restarts_of(run.trigger_context) == {"resumes": 4, "completed_calls": 26}
    # Never twice.
    assert await ae._requeue_after_restarts(db, assignment, agent, run) is None
    assert len(created) == 1


# -- Background tasks of an ended parent ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_task_claimed_after_its_parent_failed_is_cancelled(monkeypatch):
    from app.services import sub_agent

    calls: list = []

    async def _delegation(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(sub_agent, "_update_task_delegation", _delegation)
    monkeypatch.setattr(sub_agent, "_record_no_turn_ledger", lambda task: None)
    ended_runs: list = []

    async def _child_run(_db, task, *, now, error):
        ended_runs.append((task.id, error))
        return True

    monkeypatch.setattr(sub_agent, "_cancel_child_run", _child_run)

    async def _commit():
        return None

    task = SimpleNamespace(
        id=uuid.uuid4(),
        status="pending",
        error=None,
        completed_at=None,
        started_at=datetime.now(UTC),
        metadata_json={"parent_run_id": str(uuid.uuid4())},
    )
    reason = await sub_agent.cancel_task_of_gone_parent(SimpleNamespace(commit=_commit), task, parent_status="failed")
    assert task.status == "cancelled"
    assert reason.startswith(sub_agent.PARENT_ENDED_TASK_REASON) and "failed" in reason
    assert calls and calls[0][0][2] == "cancelled"
    # Its linked run is ended too, never left pending or running.
    assert ended_runs == [(task.id, reason)]
    assert "failed" in sub_agent.PARENT_GONE_STATUSES and "running" not in sub_agent.PARENT_GONE_STATUSES
