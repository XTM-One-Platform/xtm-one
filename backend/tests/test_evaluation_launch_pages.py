"""The Activity tab pages an evaluation's runs by launch, never cutting one across pages.

``GET /evaluations/{id}/launches`` pages over ``launch_key`` (the launch, then the
placebo comparison, then the minute and trigger of a run stored before launches
were recorded), newest first by each launch's latest run, and lists the runs of
every launch on its page, at most ``MAX_LAUNCH_RUNS`` (its newest) for each.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import app.models  # noqa: F401 - register model metadata
import pytest
from app.api.v1 import evaluations as evaluations_api
from app.models.agent import Agent
from app.models.evaluation import Evaluation, EvaluationRun
from app.services.evaluation.launch_key import launch_key, launch_key_sql
from sqlalchemy import select
from tests.evaluation_database import \
    _stub_audit_and_groups  # noqa: F401 - autouse fixture
from tests.evaluation_database import _admin, _make_db_full

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_T0 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)


async def _seed(sm):
    """Five launches, newest first: two runs of launch B; a comparison stored before
    launches were; two legacy runs in one minute (one launch); a 25-run launch A
    whose runs spread over two minutes; a legacy run alone in an older minute."""
    async with sm() as s:
        admin = await _admin(s)
        evaluation = Evaluation(name="Eval", family="STIX_BUNDLE")
        agent = Agent(user_id=admin.id, name="Agent")
        s.add_all([evaluation, agent])
        await s.flush()

        def run(at: datetime, **fields) -> EvaluationRun:
            return EvaluationRun(
                evaluation_id=evaluation.id,
                agent_id=agent.id,
                model_id="gpt-4.1",
                status="completed",
                trigger_reason=fields.pop("trigger_reason", "manual"),
                created_at=at,
                **fields,
            )

        launch_a, launch_b, comparison = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        runs = [run(_T0 - timedelta(hours=1), trigger_reason="schedule")]
        runs += [run(_T0 + timedelta(seconds=5 * i), launch_id=launch_a) for i in range(25)]
        runs += [run(_T0 + timedelta(minutes=10, seconds=i)) for i in range(2)]
        runs += [run(_T0 + timedelta(minutes=20, seconds=i), placebo_comparison_id=comparison) for i in range(3)]
        runs += [run(_T0 + timedelta(minutes=30, seconds=i), launch_id=launch_b) for i in range(2)]
        s.add_all(runs)
        await s.commit()
        return admin, evaluation.id, launch_a, launch_b, comparison


async def _page(sm, admin, evaluation_id, *, limit, offset):
    async with sm() as s:
        return await evaluations_api.list_launches(
            evaluation_id=str(evaluation_id), limit=limit, offset=offset, user=admin, db=s
        )


async def test_a_launch_of_25_runs_is_one_page_unit_and_the_next_page_starts_at_the_next_launch():
    sm, cleanup = await _make_db_full()
    try:
        admin, evaluation_id, launch_a, launch_b, comparison = await _seed(sm)
        pages = [await _page(sm, admin, evaluation_id, limit=2, offset=offset) for offset in (0, 2, 4)]
    finally:
        await cleanup()

    assert {page.total for page in pages} == {5}
    keys = [[launch.key for launch in page.launches] for page in pages]
    legacy_minute = f"minute:{(_T0 + timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M')}|manual"
    older_minute = f"minute:{(_T0 - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')}|schedule"
    assert keys == [
        [f"launch:{launch_b}", f"comparison:{comparison}"],
        [legacy_minute, f"launch:{launch_a}"],
        [older_minute],
    ]
    sizes = {launch.key: len(launch.runs) for page in pages for launch in page.launches}
    # The 25-run launch is whole, though its runs span two minutes.
    assert sizes[f"launch:{launch_a}"] == 25
    assert sizes == {
        f"launch:{launch_b}": 2,
        f"comparison:{comparison}": 3,
        legacy_minute: 2,
        f"launch:{launch_a}": 25,
        older_minute: 1,
    }
    assert all(len(launch.runs) == launch.run_count for page in pages for launch in page.launches)
    # Within a launch, the newest run first.
    a_runs = next(launch.runs for launch in pages[1].launches if launch.key == f"launch:{launch_a}")
    stamps = [run.created_at for run in a_runs]
    assert stamps == sorted(stamps, reverse=True)


async def test_a_page_past_the_last_launch_is_empty():
    sm, cleanup = await _make_db_full()
    try:
        admin, evaluation_id, *_ = await _seed(sm)
        page = await _page(sm, admin, evaluation_id, limit=10, offset=5)
    finally:
        await cleanup()
    assert page.launches == [] and page.total == 5


async def test_the_run_bound_falls_inside_a_launch_never_on_the_launches_after_it(monkeypatch):
    """A bound on the page's runs would fall on its oldest runs: the 25-run launch
    would take the bound and empty the two older launches, which no page lists then.
    Bounded per launch, the page keeps every launch, and the big one says how many
    runs it holds."""
    monkeypatch.setattr(evaluations_api, "MAX_LAUNCH_RUNS", 10)
    sm, cleanup = await _make_db_full()
    try:
        admin, evaluation_id, launch_a, launch_b, comparison = await _seed(sm)
        page = await _page(sm, admin, evaluation_id, limit=10, offset=0)
    finally:
        await cleanup()
    legacy_minute = f"minute:{(_T0 + timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M')}|manual"
    older_minute = f"minute:{(_T0 - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')}|schedule"
    counts = {launch.key: (len(launch.runs), launch.run_count) for launch in page.launches}
    assert counts == {
        f"launch:{launch_b}": (2, 2),
        f"comparison:{comparison}": (3, 3),
        legacy_minute: (2, 2),
        f"launch:{launch_a}": (10, 25),
        older_minute: (1, 1),
    }
    # The launch past the bound lists its newest runs.
    a_runs = next(launch.runs for launch in page.launches if launch.key == f"launch:{launch_a}")
    oldest_listed = datetime.fromisoformat(min(run.created_at for run in a_runs))
    assert oldest_listed == _T0 + timedelta(seconds=5 * 15)


async def test_two_launches_in_the_same_minute_are_two_cards():
    """What the minute grouping merged: two launches a few seconds apart."""
    sm, cleanup = await _make_db_full()
    try:
        async with sm() as s:
            admin = await _admin(s)
            evaluation = Evaluation(name="Eval", family="STIX_BUNDLE")
            agent = Agent(user_id=admin.id, name="Agent")
            s.add_all([evaluation, agent])
            await s.flush()
            first, second = uuid.uuid4(), uuid.uuid4()
            s.add_all(
                EvaluationRun(
                    evaluation_id=evaluation.id,
                    agent_id=agent.id,
                    model_id="gpt-4.1",
                    status="completed",
                    trigger_reason="manual",
                    created_at=_T0 + timedelta(seconds=seconds),
                    launch_id=launch,
                )
                for launch, seconds in ((first, 1), (first, 2), (second, 10))
            )
            await s.commit()
            evaluation_id = evaluation.id
        page = await _page(sm, admin, evaluation_id, limit=10, offset=0)
    finally:
        await cleanup()
    assert [(launch.key, len(launch.runs)) for launch in page.launches] == [
        (f"launch:{second}", 1),
        (f"launch:{first}", 2),
    ]


async def test_the_sql_key_is_the_python_key():
    """One definition: the key the page groups by in SQL is the one the cost summary
    batches by in Python."""
    sm, cleanup = await _make_db_full()
    try:
        _admin_user, evaluation_id, *_ = await _seed(sm)
        async with sm() as s:
            rows = (
                await s.execute(
                    select(EvaluationRun, launch_key_sql()).where(EvaluationRun.evaluation_id == evaluation_id)
                )
            ).all()
    finally:
        await cleanup()
    assert len(rows) == 33
    assert all(launch_key(run) == key for run, key in rows)
