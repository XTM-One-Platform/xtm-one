"""Variant runs and repeated trials never pass for the agent as configured (dev-docs/evaluation-variants.md, D6, D10).

The tripwire: no module but ``services/evaluation/reference_runs.py`` spells the
condition that leaves placebo runs out of a read (``placebo_comparison_id IS
NULL``, ``arm == "real"``), so every such read takes the variant condition with
it. On PostgreSQL: which runs each condition keeps, the run list the Overview
reads, the persona rewrite's base, the reuse rule and the re-run refusals.
"""

from __future__ import annotations

import ast
import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api import deps
from app.api.v1 import evaluations as evaluations_api
from app.core.database import get_db
from app.models.agent import Agent
from app.models.evaluation import Evaluation, EvaluationAgent, EvaluationRun
from app.models.user import User
from app.services.evaluation.reference_runs import any_in_variant_launch, configured_agent_run, reference_run
from app.services.persona_improvement import latest_baseline_run
from tests.app_sources import APP_DIR, modules
from tests.scratch_database import ALL_TABLES, scratch_database

OWNER = "services/evaluation/reference_runs.py"


def _spells_the_placebo_exclusion(node: ast.AST) -> bool:
    """``EvaluationRun.placebo_comparison_id.is_(None)`` or ``EvaluationRun.arm == "real"`` (or ``ARM_REAL``).

    ``EvaluationRun.arm == run.arm`` selects an arm's other trials, no exclusion."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "is_":
        column = node.func.value
        return (
            isinstance(column, ast.Attribute)
            and column.attr == "placebo_comparison_id"
            and isinstance(column.value, ast.Name)
            and column.value.id == "EvaluationRun"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value is None
        )
    if isinstance(node, ast.Compare) and isinstance(node.ops[0], ast.Eq):
        column = node.left
        return (
            isinstance(column, ast.Attribute)
            and column.attr == "arm"
            and isinstance(column.value, ast.Name)
            and column.value.id == "EvaluationRun"
            and any(
                (isinstance(right, ast.Constant) and right.value == "real")
                or (isinstance(right, ast.Name) and right.id == "ARM_REAL")
                for right in node.comparators
            )
        )
    return False


def _spellings(sources: Iterable[tuple[str, ast.Module]]) -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for path, module in sources
        if path != OWNER
        for node in ast.walk(module)
        if _spells_the_placebo_exclusion(node)
    ]


def test_every_read_that_leaves_placebo_runs_out_leaves_variant_runs_out():
    assert _spellings(modules(APP_DIR)) == [], (
        "Leave the runs that do not measure the agent as configured out through "
        "reference_run() or configured_agent_run() (services/evaluation/reference_runs.py), "
        "which also leave out variant runs and repeated trials"
    )


@pytest.mark.parametrize(
    ("source", "found"),
    [
        ("q.where(EvaluationRun.placebo_comparison_id.is_(None))", 1),
        ("q.where(EvaluationRun.arm == 'real')", 1),
        ("q.where(EvaluationRun.placebo_comparison_id.isnot(None))", 0),
        ("q.where(reference_run())", 0),
        ("q.where(EvaluationRun.arm == ARM_REAL)", 1),
        ("q.where(EvaluationRun.arm == run.arm)", 0),
        ("run.arm == ARM_REAL", 0),
    ],
)
def test_the_tripwire_finds_the_placebo_exclusion(source, found):
    assert len(_spellings([("module.py", ast.parse(source))])) == found


# --- On PostgreSQL ---------------------------------------------------------


def _scratch(name: str):
    return scratch_database(name, tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True)


@asynccontextmanager
async def _client(sessions, user: User) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    application.include_router(evaluations_api.router, prefix="/api/v1/evaluations")

    async def _get_db():
        async with sessions() as session:
            yield session

    async def _allowed() -> None:
        return None

    application.dependency_overrides[get_db] = _get_db
    application.dependency_overrides[deps.get_current_user] = lambda: user
    application.dependency_overrides[deps.require_ai_enabled] = _allowed
    application.dependency_overrides[deps.require_agentic_ai] = _allowed
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        yield client


async def _seed(sessions) -> SimpleNamespace:
    """One evaluation: an ordinary launch, a variant launch (reference, its second trial,
    a variant), and a placebo comparison's control run; the variant launch's runs last."""
    start = datetime.now(UTC) - timedelta(hours=1)
    async with sessions() as db:
        admin = User(email=f"a-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x", full_name="A", role="admin")
        db.add(admin)
        await db.flush()
        agent = Agent(name="Analyst", slug=f"analyst-{uuid.uuid4().hex[:8]}", user_id=admin.id)
        evaluation = Evaluation(user_id=admin.id, name="E", family="PROSE", execution_mode="full_loop")
        db.add_all([agent, evaluation])
        await db.flush()
        db.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
        variant_launch = uuid.uuid4()
        rows = {
            "ordinary": {"launch_id": uuid.uuid4()},
            "placebo": {"launch_id": uuid.uuid4(), "arm": "placebo", "placebo_comparison_id": uuid.uuid4()},
            "reference": {"launch_id": variant_launch},
            "trial": {"launch_id": variant_launch, "trial_index": 1},
            "variant": {
                "launch_id": variant_launch,
                "variant_id": uuid.uuid4(),
                "variant_snapshot": {"name": "Cooler", "revision": 1, "changes": []},
            },
        }
        runs = {}
        for position, (name, fields) in enumerate(rows.items()):
            moment = start + timedelta(minutes=position)
            runs[name] = EvaluationRun(
                evaluation_id=evaluation.id,
                agent_id=agent.id,
                model_id="m",
                trigger_reason="manual",
                status="completed",
                created_at=moment,
                completed_at=moment,
                **fields,
            )
        db.add_all(runs.values())
        await db.commit()
        return SimpleNamespace(
            admin=admin,
            agent_id=agent.id,
            evaluation_id=evaluation.id,
            ids={name: run.id for name, run in runs.items()},
        )


def _named(seed, ids: Iterable[uuid.UUID]) -> set[str]:
    by_id = {run_id: name for name, run_id in seed.ids.items()}
    return {by_id[run_id] for run_id in ids}


@pytest.mark.integration
async def test_each_condition_keeps_the_agent_as_configured():
    async with _scratch("reference_runs_conditions") as scratch:
        seed = await _seed(scratch.sessions)
        async with scratch.sessions() as db:
            reference = (await db.execute(select(EvaluationRun.id).where(reference_run()))).scalars()
            configured = (await db.execute(select(EvaluationRun.id).where(configured_agent_run()))).scalars()
            baseline = await latest_baseline_run(db, seed.evaluation_id, seed.agent_id)
            runs = {run.id: run for run in (await db.execute(select(EvaluationRun))).scalars()}
            in_launch = {name for name, run_id in seed.ids.items() if await any_in_variant_launch(db, [runs[run_id]])}

        assert _named(seed, reference) == {"ordinary", "reference"}
        # The cross-evaluation compare keeps the reference's trials and a stored comparison's real arm.
        assert _named(seed, configured) == {"ordinary", "reference", "trial"}
        assert baseline is not None
        assert _named(seed, [baseline.id]) == {"reference"}
        # The variant launch's runs never reuse, its reference included; the others reuse as before.
        assert in_launch == {"reference", "trial", "variant"}


@pytest.mark.integration
async def test_the_overview_run_list_leaves_variant_runs_and_trials_out():
    async with _scratch("reference_runs_list") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.admin) as client:
            listed = await client.get(f"/api/v1/evaluations/{seed.evaluation_id}/runs?exclude_comparisons=true")
            every = await client.get(f"/api/v1/evaluations/{seed.evaluation_id}/runs")

        assert listed.status_code == 200, listed.text
        assert _named(seed, (uuid.UUID(run["id"]) for run in listed.json())) == {"ordinary", "reference"}
        assert len(every.json()) == 5


@pytest.mark.integration
@pytest.mark.parametrize("name", ["reference", "trial", "variant"])
async def test_a_run_of_a_variant_launch_is_never_re_run_alone(name):
    async with _scratch("reference_runs_rerun") as scratch:
        seed = await _seed(scratch.sessions)
        run_id = str(seed.ids[name])
        async with _client(scratch.sessions, seed.admin) as client:
            replay = await client.post(f"/api/v1/evaluations/runs/{run_id}/replay", json={})
            rerun = await client.post(
                f"/api/v1/evaluations/{seed.evaluation_id}/trigger-from-runs", json={"run_ids": [run_id]}
            )

        for response in (replay, rerun):
            assert response.status_code == 422, response.text
            assert response.json()["detail"] == evaluations_api.VARIANT_LAUNCH_RUN_REFUSAL
