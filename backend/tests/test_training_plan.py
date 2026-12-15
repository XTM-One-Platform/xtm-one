"""The Training planning board (dev-docs/training.md > Planning board).

Hermetic: the plan's rules (stage, acceptance, next action, event payload),
the plan fields' validation, the training events in the catalog, and the flow
nodes riding ``services/evaluation/training/actions`` (faked here).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.models.training import TrainingJob
from app.services import platform_events
from app.services.evaluation.training import actions, config, plan
from app.services.evaluation.training.jobs import (TrainingJobInvalidError,
                                                   apply_plan)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


def _job(**overrides) -> TrainingJob:
    fields = {
        "id": uuid.uuid4(),
        "name": "qwen-stix",
        "status": "draft",
        "method": "sft",
        "base_model": "Qwen/Qwen3-8B",
        "adapter": "lora",
        "runner_id": uuid.uuid4(),
        "priority": "normal",
        "planned_start_at": None,
        "acceptance_verdict": None,
        "delivered_at": None,
        "evaluation_id": None,
        "error": None,
    }
    fields.update(overrides)
    return TrainingJob(**fields)


def _runner(online: bool = True):
    return SimpleNamespace(id=uuid.uuid4(), name="dgx-1", is_active=True, online=online)


@pytest.fixture(autouse=True)
def _runner_rules(monkeypatch):
    monkeypatch.setattr(plan, "is_runner_online", lambda runner: runner.online)
    monkeypatch.setattr(plan, "can_start_jobs", lambda component: None)


# ── Stage ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "scoring", "delivered", "stage"),
    [
        ("draft", None, False, "planned"),
        ("queued", None, False, "queued"),
        ("running", None, False, "training"),
        ("completed", {"status": "scoring"}, False, "scoring"),
        ("completed", {"status": "waiting"}, False, "scoring"),
        ("completed", {"status": "scored", "verdict": "better"}, False, "review"),
        ("completed", None, False, "review"),
        ("completed", {"status": "scored", "verdict": "better"}, True, "delivered"),
        ("failed", None, False, "failed"),
        ("cancelled", None, False, "failed"),
    ],
)
def test_the_stage_follows_status_scoring_and_delivery(status, scoring, delivered, stage):
    job = _job(status=status, delivered_at=NOW if delivered else None)
    assert plan.stage_of(job, scoring) == stage
    assert stage in plan.STAGES


@pytest.mark.parametrize(
    ("acceptance", "scoring", "expected"),
    [
        (None, None, True),
        ("better", {"status": "scored", "verdict": "much_better"}, True),
        ("better", {"status": "scored", "verdict": "better"}, True),
        ("better", {"status": "scored", "verdict": "similar"}, False),
        ("similar", {"status": "scored", "verdict": "chaotic"}, False),
        ("better", {"status": "scoring"}, None),
        ("better", None, False),
        ("better", {"status": "failed", "verdict": None}, False),
    ],
)
def test_acceptance_reads_the_verdict(acceptance, scoring, expected):
    assert plan.accepted(_job(status="completed", acceptance_verdict=acceptance), scoring) is expected


# ── Next action ─────────────────────────────────────────────────────────────


def _next(job, *, scoring=None, runner=None, busy=None):
    return plan.next_action(job, scoring=scoring, runner=runner, component=None, busy_with=busy, now=NOW)


def test_a_due_draft_on_a_free_runner_is_started():
    action = _next(_job(), runner=_runner())
    assert action["kind"] == "start"
    assert action["tool"] == "start_training_job"


def test_a_draft_planned_later_waits_for_its_start():
    job = _job(planned_start_at=NOW + timedelta(hours=3))
    assert _next(job, runner=_runner())["kind"] == "wait_planned_start"


@pytest.mark.parametrize(
    ("runner", "busy", "words"),
    [
        (_runner(online=False), None, "offline"),
        (_runner(), _job(name="other", status="running"), "training 'other'"),
    ],
    ids=["offline", "busy"],
)
def test_a_due_draft_waits_for_its_runner(runner, busy, words):
    action = _next(_job(), runner=runner, busy=busy)
    assert action["kind"] == "wait_runner"
    assert words in action["reason"]


def test_a_draft_with_no_runner_asks_for_one():
    assert _next(_job(runner_id=None))["kind"] == "choose_runner"


@pytest.mark.parametrize(
    ("job", "scoring", "kind"),
    [
        (_job(status="running"), None, "monitor"),
        (_job(status="completed", evaluation_id=uuid.uuid4()), {"status": "scoring"}, "wait_scoring"),
        (_job(status="completed"), None, "deliver"),
        (
            _job(status="completed", acceptance_verdict="better"),
            {"status": "scored", "verdict": "similar"},
            "review",
        ),
        (_job(status="failed", error="CUDA out of memory"), None, "diagnose"),
        (_job(status="completed", delivered_at=NOW), None, "none"),
    ],
    ids=["running", "scoring", "accepted", "below-acceptance", "failed", "delivered"],
)
def test_the_next_action_of_each_stage(job, scoring, kind):
    action = _next(job, scoring=scoring)
    assert action["kind"] == kind
    assert kind in plan.NEXT_ACTIONS


def test_a_failure_names_its_last_error_line():
    action = _next(_job(status="failed", error="line one\nCUDA out of memory"))
    assert "CUDA out of memory" in action["reason"]


# ── Events ──────────────────────────────────────────────────────────────────


def test_every_training_event_is_in_the_catalog_and_viewer_checked():
    for name in (
        plan.EVENT_PLANNED,
        plan.EVENT_DUE,
        plan.EVENT_STATUS_CHANGED,
        plan.EVENT_SCORED,
        plan.EVENT_DELIVERED,
    ):
        assert name in platform_events.PLATFORM_EVENTS
        assert name in platform_events.VIEWER_CHECKED_EVENTS


def test_the_event_payload_routes_to_the_job_and_its_filter_keys_exist():
    job = _job(status="completed", acceptance_verdict="better")
    data = plan.event_data(job, previous_status="running", scoring={"status": "scored", "verdict": "much_better"})
    assert data["object_type"] == "training_job"
    assert data["job_id"] == str(job.id)
    assert data["previous_status"] == "running"
    assert data["verdict"] == "much_better"
    assert data["accepted"] is True
    keys = set(platform_events.PLATFORM_EVENTS[plan.EVENT_SCORED]["filter_keys"])
    assert {"job_id", "status", "stage", "runner_id", "verdict", "accepted"} <= keys


@pytest.mark.asyncio
async def test_a_status_change_is_announced_once(monkeypatch):
    published: list[tuple[str, dict]] = []

    async def _publish(name, data, **_kwargs):
        published.append((name, data))
        return "e1"

    monkeypatch.setattr(platform_events, "publish", _publish)
    job = _job(status="queued")
    await plan.announce_status(job, "queued")
    assert published == []
    await plan.announce_status(job, "draft")
    assert [name for name, _ in published] == [plan.EVENT_STATUS_CHANGED]


@pytest.mark.asyncio
async def test_only_an_administrator_reads_a_training_event(monkeypatch):
    from contextlib import asynccontextmanager

    users = {
        "admin": SimpleNamespace(is_active=True, is_admin=True),
        "user": SimpleNamespace(is_active=True, is_admin=False),
    }

    class _Db:
        async def get(self, _model, uid):
            return users["admin" if uid == admin_id else "user"]

    @asynccontextmanager
    async def _session():
        yield _Db()

    admin_id = uuid.uuid4()
    monkeypatch.setattr("app.core.database.async_session", _session)
    payload = {"object_type": "training_job", "job_id": str(uuid.uuid4())}
    assert await platform_events.user_reads_object(str(admin_id), payload) is True
    assert await platform_events.user_reads_object(str(uuid.uuid4()), payload) is False


# ── Plan fields ─────────────────────────────────────────────────────────────


def test_the_plan_fields_are_checked():
    job = _job(due_event_at=NOW)
    apply_plan(job, {"priority": "urgent", "planned_start_at": "2026-12-06T22:00:00Z", "acceptance_verdict": "better"})
    assert job.priority == "urgent"
    assert job.planned_start_at == datetime(2026, 12, 6, 22, 0, tzinfo=UTC)
    # A new planned start is due again.
    assert job.due_event_at is None
    for bad in ({"priority": "asap"}, {"planned_start_at": "tomorrow"}, {"acceptance_verdict": "worse"}):
        with pytest.raises(TrainingJobInvalidError):
            apply_plan(job, bad)
    with pytest.raises(config.TrainingConfigError):
        config.check_planned_start("2026-12-06T22:00:00")  # no offset


# ── Flow nodes ──────────────────────────────────────────────────────────────


def _walker():
    from tests.test_flow_feature_nodes import _walker as walker

    return walker()


@pytest.mark.asyncio
async def test_the_next_node_branches_on_found_and_none(monkeypatch):
    async def _next_job(_user_id, *, runner_id=None):
        return {"id": "j1", "stage": "planned"} if runner_id == "r1" else None

    monkeypatch.setattr(actions, "next_job", _next_job)
    walker = _walker()
    found = await walker._exec_training("action.training_next", {"runner_id": "r1"})
    none = await walker._exec_training("action.training_next", {"runner_id": "r2"})
    assert found.next_handles == ["found"] and found.outputs["job_id"] == "j1"
    assert none.next_handles == ["none"] and none.outputs["job_id"] == ""


@pytest.mark.asyncio
async def test_a_refused_action_takes_the_fail_pin(monkeypatch):
    async def _start(_user_id, _job_id):
        raise actions.TrainingActionError("The runner dgx-1 is offline.")

    monkeypatch.setattr(actions, "start", _start)
    result = await _walker()._exec_training("action.training_control", {"job_id": "j1", "operation": "start"})
    assert result.error is None
    assert result.next_handles == ["fail"]
    assert result.outputs["error"] == "The runner dgx-1 is offline."


@pytest.mark.asyncio
async def test_deliver_hands_the_note_to_the_action(monkeypatch):
    calls: list[tuple] = []

    async def _deliver(user_id, job_id, note):
        calls.append((job_id, note))
        return {"id": job_id, "stage": "delivered", "status": "completed", "accepted": True}

    monkeypatch.setattr(actions, "deliver", _deliver)
    result = await _walker()._exec_training(
        "action.training_control", {"job_id": "j1", "operation": "deliver", "note": "served on vllm-1"}
    )
    assert result.next_handles == ["ok"]
    assert result.outputs["stage"] == "delivered"
    assert calls == [("j1", "served on vllm-1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["progression", "neutral", "regression"])
async def test_the_compare_node_branches_on_the_judges_verdict(monkeypatch, verdict):
    walker = _walker()

    async def _tool(tool, arguments):
        assert tool == "compare_evaluation_runs"
        return {"metrics": [{"metric": "score", "delta": 4.0, "verdict": verdict}]}, None

    monkeypatch.setattr(walker, "_run_evaluation_tool", _tool)
    result = await walker._exec_evaluation_compare({"baseline_run_id": "a", "candidate_run_id": "b"})
    assert result.next_handles == [verdict]
    assert result.outputs["delta"] == 4.0


@pytest.mark.asyncio
async def test_the_evaluation_node_parks_on_its_runs_until_they_end(monkeypatch):
    walker = _walker()

    async def _tool(tool, arguments):
        assert arguments == {"evaluation_id": "ev1"}
        return {"count": 2, "runs": [{"id": "r1"}, {"id": "r2"}]}, None

    monkeypatch.setattr(walker, "_run_evaluation_tool", _tool)
    parked = await walker._exec_evaluation_run({"evaluation_id": "ev1", "mode": "wait"})
    assert parked.park is not None and parked.park["kind"] == "evaluation_runs"
    assert parked.park["run_ids"] == ["r1", "r2"]

    def _run(rid, status, score):
        return SimpleNamespace(
            id=rid, status=status, model_id="m", score=score, quality_score=None, performance_score=None, error=None
        )

    done = walker._evaluation_runs_result([_run("r1", "completed", 80.0), _run("r2", "completed", 70.0)], parked.park)
    assert done.next_handles == ["ok"] and done.outputs["score"] == 80.0
    failed = walker._evaluation_runs_result([_run("r1", "completed", 80.0), _run("r2", "failed", None)], parked.park)
    assert failed.next_handles == ["fail"]


def test_the_example_flow_is_valid_but_for_its_agents():
    """The seeded example validates; only the two agent nodes wait for an agent to be picked."""
    from app.services.flow_examples import example_training_plan_graph
    from app.services.flow_graph import validate_graph

    issues = validate_graph(example_training_plan_graph()).issues
    assert {(i.node_id, i.field, i.severity) for i in issues} == {
        ("doctor", "agent_id", "warning"),
        ("review", "agent_id", "warning"),
    }
