"""Resuming failed runs and the idle deadline, against a real (throwaway) PostgreSQL database.

An evaluation's deadline bounds the time it goes without finishing an entry,
not its length: every finished entry moves it out (``_push_deadline_on_progress``).
A run failed anyway (its execution dead-lettered, an outage) is finished where it
stopped (``resume_failed_runs``): its results kept, its other entries run again.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import app.models  # noqa: F401 - register model metadata
import pytest
from app.core.config import settings
from app.models.dataset import DatasetEntry
from app.models.evaluation import (EvaluationEpisode, EvaluationResult,
                                   EvaluationRun)
from app.models.orchestration import OrchestrationExecution
from app.services import evaluation_engine as engine
from sqlalchemy import select
from tests.evaluation_database import \
    _stub_audit_and_groups  # noqa: F401 - autouse fixture
from tests.evaluation_database import (_active_runs_fixture, _linked_dataset,
                                       _make_db)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _failed_run_with_one_result(sm):
    """One failed run cut in its second entry of three, beside a completed run.

    Entry 0 finished (result, completed episode), entry 1 was cut (its
    episode failed by the dead letter, no result), entry 2 never started.
    """
    started = datetime.now(UTC) - timedelta(hours=1)
    evaluation_id, (failed_id, completed_id) = await _active_runs_fixture(
        sm,
        [
            (
                "failed",
                uuid.uuid4(),
                {
                    "started_at": started,
                    "completed_at": datetime.now(UTC),
                    "duration_seconds": 3600,
                    "error": "Deadline exceeded",
                    "execution_mode": "agentic",
                    "total_entries": 3,
                    "completed_entries": 1,
                },
            ),
            ("completed", uuid.uuid4(), {"started_at": started, "completed_at": datetime.now(UTC)}),
        ],
    )
    async with sm() as s:
        from app.models.evaluation import Evaluation

        evaluation = await s.get(Evaluation, evaluation_id)
        dataset = await _linked_dataset(s, evaluation, family="STIX_BUNDLE")
        for position in (1, 2):
            s.add(DatasetEntry(dataset_id=dataset.id, position=position, expected_answer="a"))
        await s.commit()
        entries = (
            (
                await s.execute(
                    select(DatasetEntry.id).where(DatasetEntry.dataset_id == dataset.id).order_by(DatasetEntry.position)
                )
            )
            .scalars()
            .all()
        )
        s.add(EvaluationResult(run_id=failed_id, entry_id=entries[0], agent_output="done", score=80))
        s.add(
            EvaluationEpisode(
                run_id=failed_id,
                entry_id=entries[0],
                correlation_id=f"eval:{failed_id}:{entries[0]}",
                status="completed",
            )
        )
        s.add(
            EvaluationEpisode(
                run_id=failed_id,
                entry_id=entries[1],
                correlation_id=f"eval:{failed_id}:{entries[1]}",
                status="failed",
            )
        )
        await s.commit()
    return evaluation_id, failed_id, completed_id, list(entries), started


async def test_a_failed_run_resumes_from_its_finished_entries():
    sm, cleanup = await _make_db()
    try:
        evaluation_id, failed_id, completed_id, entries, started = await _failed_run_with_one_result(sm)

        async with sm() as s:
            resumed, execution = await engine.resume_failed_runs(s, str(evaluation_id), [failed_id, completed_id])
            await s.commit()
            assert [run.id for run in resumed] == [failed_id]
            assert execution is not None
            execution_id = execution.id

        async with sm() as s:
            run = await s.get(EvaluationRun, failed_id)
            assert run.status == "pending"
            assert run.error is None and run.completed_at is None and run.duration_seconds is None
            # Kept: its first start, and the settings stamped then.
            assert run.started_at == started
            assert run.execution_mode == "agentic"
            assert run.owner_execution_id == execution_id
            # Only the finished entry is skipped: its result and episode stay, the cut one is redone.
            assert await engine._settled_entries(s, failed_id) == {entries[0]}
            episodes = (
                (await s.execute(select(EvaluationEpisode.entry_id).where(EvaluationEpisode.run_id == failed_id)))
                .scalars()
                .all()
            )
            assert episodes == [entries[0]]
            results = (
                (await s.execute(select(EvaluationResult.entry_id).where(EvaluationResult.run_id == failed_id)))
                .scalars()
                .all()
            )
            assert results == [entries[0]]
            # The completed run beside it is not touched.
            assert (await s.get(EvaluationRun, completed_id)).status == "completed"
            staged = await s.get(OrchestrationExecution, execution_id)
            assert staged.adapter == "evaluation"
            assert staged.payload["evaluation_id"] == str(evaluation_id)
    finally:
        await cleanup()


async def test_a_run_no_longer_failed_is_not_resumed_twice():
    sm, cleanup = await _make_db()
    try:
        evaluation_id, failed_id, _completed_id, _entries, _started = await _failed_run_with_one_result(sm)
        async with sm() as s:
            await engine.resume_failed_runs(s, str(evaluation_id), [failed_id])
            await s.commit()
        async with sm() as s:
            resumed, execution = await engine.resume_failed_runs(s, str(evaluation_id), [failed_id])
            assert (resumed, execution) == ([], None)
            executions = (await s.execute(select(OrchestrationExecution.id))).scalars().all()
            assert len(executions) == 1
    finally:
        await cleanup()


async def _running_execution(sm, *, worker_id: str, deadline_at: datetime) -> uuid.UUID:
    async with sm() as s:
        execution = OrchestrationExecution(
            id=uuid.uuid4(),
            adapter="evaluation",
            state="running",
            payload={},
            run_at=datetime.now(UTC),
            deadline_at=deadline_at,
            attempt_count=1,
            max_attempts=3,
            lease_owner=worker_id,
            lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        s.add(execution)
        await s.commit()
        return execution.id


@pytest.fixture
def _engine_sessions(monkeypatch):
    """Point ``_push_deadline_on_progress``'s own session at the scratch database."""

    def _use(sm):
        monkeypatch.setattr("app.core.database.async_session", sm)

    return _use


async def test_a_finished_entry_gives_the_evaluation_a_whole_idle_budget(_engine_sessions):
    sm, cleanup = await _make_db()
    try:
        _engine_sessions(sm)
        soon = datetime.now(UTC) + timedelta(seconds=30)
        execution_id = await _running_execution(sm, worker_id="w1", deadline_at=soon)

        before = datetime.now(UTC)
        await engine._push_deadline_on_progress((execution_id, "w1"), 3600)

        async with sm() as s:
            deadline_at = (await s.get(OrchestrationExecution, execution_id)).deadline_at
        expected = before + timedelta(seconds=3600 + settings.orchestration_grace_seconds)
        assert abs((deadline_at - expected).total_seconds()) < 60
    finally:
        await cleanup()


async def test_the_deadline_never_moves_in_nor_for_another_worker(_engine_sessions):
    sm, cleanup = await _make_db()
    try:
        _engine_sessions(sm)
        far = datetime.now(UTC) + timedelta(days=2)
        ours = await _running_execution(sm, worker_id="w1", deadline_at=far)
        soon = datetime.now(UTC) + timedelta(seconds=30)
        theirs = await _running_execution(sm, worker_id="w2", deadline_at=soon)

        await engine._push_deadline_on_progress((ours, "w1"), 3600)
        # Taken back by another worker: nothing written, nothing raised.
        await engine._push_deadline_on_progress((theirs, "w1"), 3600)

        async with sm() as s:
            assert (await s.get(OrchestrationExecution, ours)).deadline_at == far
            assert (await s.get(OrchestrationExecution, theirs)).deadline_at == soon
    finally:
        await cleanup()


async def test_the_resume_route_finishes_the_failed_runs_and_refuses_when_none_is(monkeypatch):
    """``POST /evaluations/{id}/resume-runs``: the failed run is put back, a completed one is left as it is."""
    from app.api.v1 import evaluations as evaluations_api
    from app.api.v1.schemas.evaluation import ResumeEvaluationRunsRequest
    from app.models.agent import Agent
    from app.models.evaluation import Evaluation
    from fastapi import HTTPException
    from tests.evaluation_database import _admin, _make_db_full

    async def _noop_wake():
        return None

    monkeypatch.setattr("app.services.orchestration_engine.notify_orchestration_wake", _noop_wake)

    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin = await _admin(s)
            evaluation = Evaluation(
                name="Eval", family="STIX_BUNDLE", model_ids=["gpt-4.1"], use_agent_default_model=False
            )
            s.add(evaluation)
            await s.flush()
            await _linked_dataset(s, evaluation, family="STIX_BUNDLE")
            agent = Agent(user_id=admin.id, name="Agent", skip_llm=True)
            s.add(agent)
            await s.flush()
            failed = EvaluationRun(
                evaluation_id=evaluation.id,
                agent_id=agent.id,
                model_id="gpt-4.1",
                status="failed",
                trigger_reason="manual",
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
                error="Deadline exceeded",
            )
            completed = EvaluationRun(
                evaluation_id=evaluation.id,
                agent_id=agent.id,
                model_id="gpt-4.1",
                status="completed",
                trigger_reason="manual",
            )
            s.add_all([failed, completed])
            await s.commit()

            answered = await evaluations_api.resume_evaluation_runs(
                evaluation_id=str(evaluation.id),
                body=ResumeEvaluationRunsRequest(run_ids=[str(failed.id), str(completed.id)]),
                user=admin,
                db=s,
            )
            assert [run["id"] for run in answered] == [str(failed.id)]

            # Resumed already: nothing failed is left to resume.
            with pytest.raises(HTTPException) as refused:
                await evaluations_api.resume_evaluation_runs(
                    evaluation_id=str(evaluation.id),
                    body=ResumeEvaluationRunsRequest(run_ids=[str(failed.id), str(completed.id)]),
                    user=admin,
                    db=s,
                )
            assert refused.value.status_code == 409

        async with sm() as s2:
            after = await s2.get(EvaluationRun, failed.id)
            assert after.status == "pending" and after.error is None and after.owner_execution_id is not None
            assert (await s2.get(EvaluationRun, completed.id)).status == "completed"
    finally:
        await cleanup()
