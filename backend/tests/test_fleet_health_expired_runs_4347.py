"""Runs expired or superseded before start are seen and an expired event run is replayed once (#4347).

A worker outage longer than the queue bound ends every waiting run with no
worker starting it: event runs ``expired_not_started`` (their event lost),
schedule fires ``superseded``. ``get_fleet_health`` now answers them as
``runs_expired_before_start`` (high when an event run expired), a schedule
whose every fire of the window never started as ``assignment_silent``, and an
open starvation episode as ``worker_starvation``; an expired event run is
replayed once (``requeued_after_expiry``), else announced on ``run.failed``
with ``expired_before_start`` true.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.services import assignment_engine as ae
from app.services import fleet_health_signals as signals
from app.services import orchestration_engine as engine
from app.services import platform_events as pe
from app.services import run_queue_starvation as starvation
from app.services.orchestration_adapters import \
    assignment as assignment_adapter
from sqlalchemy import true

NOW = datetime(2026, 12, 8, 19, 30, tzinfo=UTC)


# -- the pure rules ------------------------------------------------------------------------------


def _rows():
    event, schedule = "a-event", "a-schedule"
    return [
        (event, "r1", "expired_not_started", "integration_event", NOW - timedelta(hours=1, minutes=40)),
        *[(schedule, f"s{i}", "superseded", "schedule", NOW - timedelta(minutes=15 * (8 - i))) for i in range(8)],
        (schedule, "s-ok", None, "schedule", NOW - timedelta(minutes=5)),
    ]


def test_unstarted_runs_are_grouped_per_assignment_with_their_span():
    groups = signals.group_unstarted_runs(_rows())
    assert set(groups) == {"a-event", "a-schedule"}
    assert groups["a-event"].expired == 1 and groups["a-event"].expired_events == 1
    sched = groups["a-schedule"]
    assert sched.superseded == 8 and sched.expired == 0 and len(sched.run_ids) == 8
    assert "s-ok" not in sched.run_ids
    assert sched.oldest == NOW - timedelta(minutes=120) and sched.newest == NOW - timedelta(minutes=15)


def test_an_expired_event_run_is_high_superseded_fires_alone_are_medium():
    assert signals.unstarted_severity(signals.group_unstarted_runs(_rows())) == "high"
    only_fires = [r for r in _rows() if r[0] == "a-schedule"]
    assert signals.unstarted_severity(signals.group_unstarted_runs(only_fires)) == "medium"
    # An expired schedule fire carries no event: medium too.
    expired_fire = [("a", "r", "expired_not_started", "schedule", NOW)]
    assert signals.unstarted_severity(signals.group_unstarted_runs(expired_fire)) == "medium"


def test_the_summary_names_the_counts_and_the_lost_events():
    text = signals.unstarted_summary(signals.group_unstarted_runs(_rows()))
    assert text.startswith("9 run(s) of 2 assignment(s) ended with no worker starting them in the last 24h")
    assert "1 of them event-triggered" in text
    assert "assignment a-schedule: 8 superseded" in text and "assignment a-event: 1 expired" in text


def test_a_schedule_whose_every_fire_never_started_is_silent():
    assert signals.fires_never_started(8, 8)
    assert not signals.fires_never_started(9, 8)
    assert not signals.fires_never_started(0, 0)


def test_the_kinds_are_documented_and_owner_fixed():
    for kind in ("runs_expired_before_start", "worker_starvation"):
        assert signals.FINDING_FIX[kind] == signals.FIX_OWNER and signals.FINDING_ADVICE[kind]


def test_severity_is_answered_only_when_set():
    graded = signals._finding("runs_expired_before_start", "x", ["r1"], severity="high").as_dict()
    assert graded["severity"] == "high"
    assert "severity" not in signals._finding("past_due", "x", ["i1"]).as_dict()


# -- the fleet health read -----------------------------------------------------------------------


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _Db:
    """Answers each execute with the next result, in the order the read issues them."""

    def __init__(self, *results):
        self._results = list(results)
        self.statements = []

    async def execute(self, statement, *_a, **_k):
        self.statements.append(statement)
        return _Result(self._results.pop(0))


@pytest.mark.asyncio
async def test_get_fleet_health_lists_the_expired_runs_and_the_silent_schedule(monkeypatch):
    event_aid, sched_aid = uuid.uuid4(), uuid.uuid4()
    assignments = [
        (event_aid, "integration_event", {}, NOW - timedelta(days=30), NOW - timedelta(hours=2), None),
        # Every superseded fire stamped last_triggered_at: no missed slot by the cron alone.
        (sched_aid, "schedule", {"cron": "*/15 * * * *"}, NOW - timedelta(days=30), NOW - timedelta(minutes=15), None),
    ]
    unstarted = [
        (event_aid, "r1", "expired_not_started", NOW - timedelta(hours=1)),
        *[(sched_aid, f"s{i}", "superseded", NOW - timedelta(minutes=15 * (i + 1))) for i in range(8)],
    ]
    fired = [(sched_aid, 8)]
    db = _Db(assignments, unstarted, fired, [])
    monkeypatch.setattr(signals, "_dropped_delivery_findings", AsyncMock(return_value=[]))

    findings = await signals._assignment_findings(db, [uuid.uuid4()], run_scope=true(), now=NOW)

    by_kind = {f.kind: f for f in findings}
    expired = by_kind["runs_expired_before_start"]
    assert expired.severity == "high" and expired.count == 9
    assert "r1" in expired.evidence and "s0" in expired.evidence
    assert by_kind["assignment_silent"].evidence == [str(sched_aid)]
    assert "assignment_failing" not in by_kind


@pytest.mark.asyncio
async def test_a_schedule_with_one_fire_that_ran_is_not_made_silent(monkeypatch):
    sched_aid = uuid.uuid4()
    assignments = [
        (sched_aid, "schedule", {"cron": "*/15 * * * *"}, NOW - timedelta(days=30), NOW - timedelta(minutes=15), None)
    ]
    unstarted = [(sched_aid, "s1", "superseded", NOW - timedelta(minutes=30))]
    db = _Db(assignments, unstarted, [(sched_aid, 5)], [])
    monkeypatch.setattr(signals, "_dropped_delivery_findings", AsyncMock(return_value=[]))

    findings = await signals._assignment_findings(db, [uuid.uuid4()], run_scope=true(), now=NOW)

    kinds = {f.kind: f for f in findings}
    assert kinds["runs_expired_before_start"].severity == "medium"
    assert "assignment_silent" not in kinds


@pytest.mark.asyncio
async def test_no_unstarted_run_adds_no_finding(monkeypatch):
    aid = uuid.uuid4()
    db = _Db([(aid, "integration_event", {}, NOW - timedelta(days=1), None, None)], [], [])
    monkeypatch.setattr(signals, "_dropped_delivery_findings", AsyncMock(return_value=[]))
    assert await signals._assignment_findings(db, [uuid.uuid4()], run_scope=true(), now=NOW) == []


@pytest.mark.asyncio
async def test_an_open_starvation_episode_is_a_worker_starvation_finding(monkeypatch):
    episode = {
        "since": "2026-12-08T17:30:00+00:00",
        "waiting": 32,
        "oldest_wait_seconds": 5400,
        "expired_before_start": 4,
    }
    monkeypatch.setattr(starvation, "open_starvation_episode", AsyncMock(return_value=episode))
    [finding] = await signals._starvation_findings(None, now=NOW)  # type: ignore[arg-type]
    assert finding.kind == "worker_starvation" and finding.severity == "high"
    assert "since 2026-12-08T17:30:00+00:00" in finding.summary
    assert finding.evidence == ["since:2026-12-08T17:30:00+00:00"]
    # The episode's counts span every tenant: none reaches the fleet owner.
    for platform_wide in ("32", "5400", "4 run(s)"):
        assert platform_wide not in finding.summary
    monkeypatch.setattr(starvation, "open_starvation_episode", AsyncMock(return_value=None))
    assert await signals._starvation_findings(None, now=NOW) == []  # type: ignore[arg-type]


class _Redis:
    def __init__(self, value):
        self.value = value

    async def get(self, _key):
        return self.value


@pytest.mark.asyncio
async def test_the_open_episode_is_read_from_its_key_and_the_queue(monkeypatch):
    monkeypatch.setattr(starvation, "_starvation", AsyncMock(return_value=(12, 4000.6, 2)))
    redis = _Redis(b"2026-12-08T17:30:00+00:00")
    episode = await starvation.open_starvation_episode(None, now=NOW, redis=redis)  # type: ignore[arg-type]
    assert episode == {
        "since": "2026-12-08T17:30:00+00:00",
        "waiting": 12,
        "oldest_wait_seconds": 4000,
        "expired_before_start": 2,
    }
    assert await starvation.open_starvation_episode(None, now=NOW, redis=_Redis(None)) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_unreadable_episode_answers_none(monkeypatch):
    monkeypatch.setattr(starvation, "_starvation", AsyncMock(side_effect=RuntimeError("db down")))
    assert await starvation.open_starvation_episode(None, now=NOW, redis=_Redis("x")) is None  # type: ignore[arg-type]


# -- the replay of an expired event run ----------------------------------------------------------


def _run(context):
    return SimpleNamespace(
        id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        is_company_managed=True,
        parent_run_id=None,
        status="pending",
        error=None,
        trigger_payload={"event": "control_validation.ingested"},
        trigger_context=context,
        failure_cause=None,
        failure_determination=None,
        completed_at=None,
        stop_reason=None,
        retry_count=0,
    )


def test_only_an_event_run_never_replayed_may_be_replayed():
    assert ae.may_replay_after_expiry(_run({"type": "integration_event"}))
    assert ae.may_replay_after_expiry(_run({"type": "platform_event"}))
    assert ae.may_replay_after_expiry(_run({"type": "webhook"}))
    assert not ae.may_replay_after_expiry(_run({"type": "schedule"}))
    assert not ae.may_replay_after_expiry(_run({"type": "work_item"}))
    assert not ae.may_replay_after_expiry(_run({"type": "integration_event", ae.REQUEUED_AFTER_EXPIRY_KEY: "r0"}))
    assert not ae.may_replay_after_expiry(_run({"type": "integration_event", "requeued_as": "r2"}))


def test_the_replay_is_on_unless_the_assignment_turns_it_off():
    assert ae.replays_expired_runs(SimpleNamespace(trigger_config={}))
    assert ae.replays_expired_runs(SimpleNamespace(trigger_config=None))
    assert not ae.replays_expired_runs(SimpleNamespace(trigger_config={"replay_expired_runs": False}))


class _EngineDb:
    def __init__(self, assignment, agent):
        self._by_class = {"Assignment": assignment, "Agent": agent}
        self.added = []

    async def get(self, model, _id):
        return self._by_class.get(model.__name__)

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        for row in self.added:
            if getattr(row, "id", None) is None:
                row.id = uuid.uuid4()


def _patch_engine(monkeypatch, created):
    async def _create_execution(_db, **kwargs):
        created.append(kwargs)

    monkeypatch.setattr(ae, "create_execution", _create_execution)
    monkeypatch.setattr(ae, "is_paused_by_deactivated_owner", AsyncMock(return_value=False))
    monkeypatch.setattr(ae, "can_open_continued_run", AsyncMock(return_value=True))
    monkeypatch.setattr(ae, "resolve_run_max_iterations", AsyncMock(return_value=10))


@pytest.mark.asyncio
async def test_an_expired_event_run_is_replayed_once_with_a_fresh_queue_bound(monkeypatch):
    created: list[dict] = []
    _patch_engine(monkeypatch, created)
    assignment = SimpleNamespace(
        id=uuid.uuid4(), agent_id=uuid.uuid4(), enabled=True, timeout_seconds=600, trigger_config={}
    )
    agent = SimpleNamespace(id=assignment.agent_id, enabled=True, is_builtin=False)
    db = _EngineDb(assignment, agent)
    run = _run({"type": "integration_event", "queue": {"queue_wait_seconds": 3629.0, "started": False}})

    fresh_id = await ae.requeue_after_expiry(db, run)  # type: ignore[arg-type]

    assert fresh_id is not None and len(created) == 1
    fresh = db.added[0]
    assert fresh.trigger_payload == run.trigger_payload and fresh.status == "pending"
    assert fresh.trigger_context[ae.REQUEUED_AFTER_EXPIRY_KEY] == str(run.id)
    assert "queue" not in fresh.trigger_context
    assert created[0]["payload"][engine.START_BUDGET_PAYLOAD_KEY] > 600
    assert created[0]["deadline_at"] is not None
    assert run.trigger_context["requeued_as"] == fresh_id
    # Never twice: the run already replayed, and the replay itself if it expires again.
    assert await ae.requeue_after_expiry(db, run) is None  # type: ignore[arg-type]
    assert await ae.requeue_after_expiry(db, _run(dict(fresh.trigger_context))) is None  # type: ignore[arg-type]
    assert len(created) == 1


@pytest.mark.asyncio
async def test_no_replay_when_the_assignment_turns_it_off_or_is_disabled(monkeypatch):
    created: list[dict] = []
    _patch_engine(monkeypatch, created)
    agent = SimpleNamespace(enabled=True, is_builtin=False)
    off = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        enabled=True,
        timeout_seconds=600,
        trigger_config={"replay_expired_runs": False},
    )
    disabled = SimpleNamespace(
        id=uuid.uuid4(), agent_id=uuid.uuid4(), enabled=False, timeout_seconds=600, trigger_config={}
    )
    for assignment in (off, disabled):
        db = _EngineDb(assignment, agent)
        assert await ae.requeue_after_expiry(db, _run({"type": "webhook"})) is None  # type: ignore[arg-type]
    assert created == []


class _AdapterDb:
    def __init__(self, run):
        self._run = run
        self.commits = 0

    async def execute(self, *_a, **_k):
        return SimpleNamespace(scalar_one_or_none=lambda: self._run)

    async def flush(self):
        return None

    async def commit(self):
        self.commits += 1


def _expired_execution(run):
    return SimpleNamespace(
        payload={
            "run_id": str(run.id),
            engine.START_BUDGET_PAYLOAD_KEY: 720.0,
            engine.EXPIRED_BEFORE_START_PAYLOAD_KEY: True,
            engine.QUEUE_WAIT_PAYLOAD_KEY: 3629.0,
        },
        state="dead_letter",
        attempt_count=0,
        max_attempts=3,
        deadline_at=None,
        last_error="x",
    )


async def _dead_letter(run, *, replayed_as):
    published = AsyncMock()
    requeue = AsyncMock(return_value=replayed_as)
    with (
        patch("app.services.assignment_engine._publish_run_failed", published),
        patch("app.services.assignment_engine.requeue_after_expiry", requeue),
    ):
        db = _AdapterDb(run)
        await assignment_adapter.AssignmentAdapter().on_dead_letter(SimpleNamespace(db=db), _expired_execution(run))
    return published, requeue, db


@pytest.mark.asyncio
async def test_an_expired_event_run_is_replayed_and_publishes_no_run_failed():
    run = _run({"type": "integration_event"})
    published, requeue, db = await _dead_letter(run, replayed_as="fresh-1")
    assert run.status == "skipped" and run.stop_reason == "expired_not_started"
    requeue.assert_awaited_once()
    published.assert_not_awaited()
    assert db.commits == 1


@pytest.mark.asyncio
async def test_an_expired_event_run_not_replayed_publishes_run_failed():
    run = _run({"type": "platform_event"})
    published, requeue, _db = await _dead_letter(run, replayed_as=None)
    requeue.assert_awaited_once()
    published.assert_awaited_once()
    assert published.await_args.args[0] is run


@pytest.mark.asyncio
async def test_an_expired_schedule_fire_is_neither_replayed_nor_announced():
    run = _run({"type": "schedule"})
    published, requeue, _db = await _dead_letter(run, replayed_as="never")
    requeue.assert_not_awaited()
    published.assert_not_awaited()


def test_run_failed_says_expired_before_start_and_filters_on_it():
    data = pe.run_data(run_id="r", agent_id="a", reason="failed", expired_before_start=True)
    assert data["expired_before_start"] is True
    assert pe.run_data(run_id="r", agent_id="a", reason="failed")["expired_before_start"] is False
    assert "expired_before_start" in pe.PLATFORM_EVENTS["run.failed"]["filter_keys"]


def test_the_engine_and_the_adapter_agree_on_the_stop_reason():
    assert ae.EXPIRED_NOT_STARTED_STOP_REASON == assignment_adapter.EXPIRED_NOT_STARTED_STOP_REASON
    assert signals.EXPIRED_NOT_STARTED == assignment_adapter.EXPIRED_NOT_STARTED_STOP_REASON
    from app.services.schedule_overlap import SUPERSEDED_STOP_REASON

    assert signals.SUPERSEDED == SUPERSEDED_STOP_REASON
    assert signals.EVENT_TRIGGER_TYPES == ae.EVENT_RUN_TRIGGER_TYPES
