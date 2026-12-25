"""The department an agent serves, in LLM analytics, against PostgreSQL (#6349).

Usage of a built-in agent with no acting person behind it - an unattended
assignment run, a webhook or channel bot (attributed to the agent's owner),
the sub-agents of such a run - counts for the agent's cost department, else
its home fleet's, else the owner's. A person's own usage keeps their
department. Any other agent counts for its owner
(``test_agent_owner_accountability_postgres.py``, #6650).
One synthetic tenant: one owner of three agents (a built-in one with its own
cost department, a built-in one in a fleet with one, a plain one), nothing
from a real one. The ``c6349costdept1`` revision is run on rollup rows here too (rule 9 of
dev-docs/reference/migrations-safety.md).
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.department import Department
from app.models.fleet import Fleet, FleetMember
from app.models.llm_trace import LLMDailyStats, LLMTrace
from app.models.user import User
from app.services.tracing.attribution import BASIS_AGENT, BASIS_FLEET, BASIS_OWNER, BASIS_PERSON
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TABLES = [table for table in Base.metadata.sorted_tables if table.name != "embeddings"]
_REVISION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "c6349costdept1_add_agent_and_fleet_cost_department.py"
)


@dataclass
class Tenant:
    sessions: Any
    owner: User
    admin: User
    departments: dict[str, uuid.UUID]
    agents: dict[str, uuid.UUID]
    #: agent key -> (unattended run, run a person triggered by hand).
    runs: dict[str, tuple[uuid.UUID, uuid.UUID]] = field(default_factory=dict)


@asynccontextmanager
async def _tenant(*, cost_departments: bool = True) -> AsyncIterator[Tenant]:
    """One owner (directory department Office) of three agents: ``legal`` with its own
    cost department, ``finance`` in a fleet whose cost department is Finance, ``plain``
    with neither. *cost_departments* False leaves both unset, to be set later."""
    from app.services.departments import invalidate_department_map
    from app.services.workspaces import create_workspace

    async with scratch_database("cost_department", tables=_TABLES, extensions=("vector",)) as db:
        async with db.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO platform_settings (id, created_at, updated_at) VALUES (:id, now(), now())"),
                {"id": str(uuid.uuid4())},
            )
        invalidate_department_map()
        async with db.sessions() as session:
            departments: dict[str, uuid.UUID] = {}
            for name in ("Office", "Legal", "Finance"):
                department = Department(name=name)
                session.add(department)
                await session.flush()
                departments[name] = department.id
            owner = User(
                email="owner@example.test",
                hashed_password="x",
                full_name="Owner",
                is_active=True,
                role="user",
                directory_department="Office",
            )
            admin = User(
                email="admin@example.test", hashed_password="x", full_name="Admin", is_active=True, role="admin"
            )
            session.add_all([owner, admin])
            await session.flush()
            agents: dict[str, uuid.UUID] = {}
            for key in ("legal", "finance", "plain"):
                agent = Agent(
                    name=f"{key.title()} desk",
                    user_id=owner.id,
                    # A cost department is applied to a built-in agent only (#6650).
                    is_builtin=key != "plain",
                    cost_department_id=departments["Legal"] if key == "legal" and cost_departments else None,
                )
                session.add(agent)
                await session.flush()
                agents[key] = agent.id
            workspace = await create_workspace(session, user_id=owner.id, name="Offices")
            fleet = Fleet(
                user_id=owner.id,
                slug="finance-office",
                name="Finance Office",
                workspace_id=workspace.id,
                cost_department_id=departments["Finance"] if cost_departments else None,
            )
            session.add(fleet)
            await session.flush()
            session.add(FleetMember(fleet_id=fleet.id, agent_id=agents["finance"], role="member"))
            tenant = Tenant(db.sessions, owner, admin, departments, agents)
            for key, agent_id in agents.items():
                assignment = Assignment(
                    agent_id=agent_id, user_id=owner.id, name=f"{key} digest", trigger_type="schedule", prompt="x"
                )
                session.add(assignment)
                await session.flush()
                unattended = AssignmentRun(assignment_id=assignment.id, agent_id=agent_id, user_id=owner.id)
                by_hand = AssignmentRun(
                    assignment_id=assignment.id, agent_id=agent_id, user_id=owner.id, triggered_by_user_id=owner.id
                )
                session.add_all([unattended, by_hand])
                await session.flush()
                tenant.runs[key] = (unattended.id, by_hand.id)
            await session.commit()
        invalidate_department_map()
        yield tenant
        invalidate_department_map()


def _trace(started_at: datetime, **refs: Any) -> Any:
    from app.services.tracing.base import TraceData

    return TraceData(id=uuid.uuid4(), source=refs.pop("source", "assignment"), name="t", started_at=started_at, **refs)


async def _flush(tenant: Tenant, *traces: Any) -> dict[uuid.UUID, LLMTrace]:
    from app.services.tracing.local_sink import LocalPGSink

    sink = LocalPGSink(session_factory=tenant.sessions)
    for trace in traces:
        await sink.flush_trace(trace, [])
    assert sink.tracing_errors == 0
    async with tenant.sessions() as session:
        rows = await session.execute(select(LLMTrace).where(LLMTrace.id.in_([trace.id for trace in traces])))
        return {row.id: row for row in rows.scalars()}


async def _call(user: User, **args: Any) -> dict[str, Any]:
    from app.services.builtin_tools import build_platform_insights_tools

    _defs, executor = build_platform_insights_tools(str(user.id), chart_sink=[])
    handler: Any = executor.handler("query_platform_analytics")
    raw = await handler(**args)
    result = json.loads(str(raw))
    assert isinstance(result, dict), raw
    return result


def _by_label(result: dict[str, Any]) -> dict[str, float]:
    values: dict[str, float] = {}
    for row in result["rows"]:
        values[row["dimension"]] = values.get(row["dimension"], 0) + row["value"]
    return values


async def test_each_attribution_branch_places_its_department() -> None:
    async with _tenant() as tenant:
        now = datetime.now(UTC) - timedelta(minutes=5)
        legal_run = _trace(now, agent_id=tenant.agents["legal"], assignment_run_id=tenant.runs["legal"][0])
        fleet_run = _trace(now, agent_id=tenant.agents["finance"], assignment_run_id=tenant.runs["finance"][0])
        plain_run = _trace(now, agent_id=tenant.agents["plain"], assignment_run_id=tenant.runs["plain"][0])
        by_hand = _trace(now, agent_id=tenant.agents["legal"], assignment_run_id=tenant.runs["legal"][1])
        chat = _trace(now, source="agent-chat", agent_id=tenant.agents["legal"], user_id=tenant.owner.id)
        webhook = _trace(now, source="agent-chat", agent_id=tenant.agents["finance"])
        rows = await _flush(tenant, legal_run, fleet_run, plain_run, by_hand, chat, webhook)
        # Written after its parent: a sub-agent the Legal run consulted, an agent of no cost department.
        child = _trace(
            now + timedelta(seconds=1),
            source="agent-chat",
            agent_id=tenant.agents["plain"],
            parent_trace_id=legal_run.id,
        )
        rows.update(await _flush(tenant, child))

        placed = {trace_id: (row.department_id, row.department_basis) for trace_id, row in rows.items()}
        legal, finance, office = (tenant.departments[name] for name in ("Legal", "Finance", "Office"))
        assert placed[legal_run.id] == (legal, BASIS_AGENT)
        assert placed[fleet_run.id] == (finance, BASIS_FLEET)
        assert placed[plain_run.id] == (office, BASIS_OWNER)
        # A run a person started by hand, and a person's chat, count for that person.
        assert placed[by_hand.id] == (office, BASIS_PERSON)
        assert placed[chat.id] == (office, BASIS_PERSON)
        # A webhook (attributed to the agent's owner) counts for the agent's fleet.
        assert rows[webhook.id].attribution == "agent_owner"
        assert placed[webhook.id] == (finance, BASIS_FLEET)
        # The consulted agent counts for its own owner (#6650), not for the run it serves.
        assert rows[child.id].attribution == "parent"
        assert placed[child.id] == (office, BASIS_OWNER)
        # The person it counts for never changes: only the department.
        assert {row.attributed_user_id for row in rows.values()} == {tenant.owner.id}


async def test_group_by_department_moves_the_runs_and_keeps_the_total() -> None:
    async with _tenant() as tenant:
        now = datetime.now(UTC) - timedelta(minutes=5)
        traces = [
            _trace(now, agent_id=tenant.agents[key], assignment_run_id=tenant.runs[key][0])
            for key in ("legal", "legal", "finance", "plain")
        ]
        traces.append(_trace(now, source="agent-chat", agent_id=tenant.agents["legal"], user_id=tenant.owner.id))
        await _flush(tenant, *traces)

        result = await _call(tenant.admin, metric="traces", group_by="department", period="7d")
        assert _by_label(result) == {"Legal": 2, "Finance": 1, "Office": 2}
        assert result["totals"]["trace_count"] == len(traces)
        by_basis = await _call(tenant.admin, metric="traces", group_by="attribution_basis", period="7d")
        assert {row["dimension_id"]: row["value"] for row in by_basis["rows"]} == {
            BASIS_AGENT: 2,
            BASIS_FLEET: 1,
            BASIS_OWNER: 1,
            BASIS_PERSON: 1,
        }
        split = await _call(
            tenant.admin, metric="traces", group_by="department", split_by="attribution_basis", period="7d"
        )
        assert sum(row["value"] for row in split["rows"]) == len(traces)


async def test_a_reattribution_moves_the_window_since_its_day_and_says_so() -> None:
    from app.services.tracing.attribution_backfill import restart_walk, run_attribution_backfill

    async with _tenant(cost_departments=False) as tenant:
        recent = datetime.now(UTC) - timedelta(minutes=5)
        older = datetime.now(UTC) - timedelta(days=40)
        legal = tenant.agents["legal"]
        unattended = tenant.runs["legal"][0]
        rows = await _flush(
            tenant,
            _trace(recent, agent_id=legal, assignment_run_id=unattended),
            _trace(recent - timedelta(days=10), agent_id=legal, assignment_run_id=unattended),
            _trace(older, agent_id=legal, assignment_run_id=unattended),
        )
        assert {row.department_basis for row in rows.values()} == {BASIS_OWNER}
        async with tenant.sessions() as session:
            for _ in range(10):
                if (await run_attribution_backfill(session, budget_seconds=600)).completed:
                    break
        before = await _call(tenant.admin, metric="traces", group_by="department", period="90d")
        assert _by_label(before) == {"Office": 3}

        # The agent now names the department it serves; the last 30 days are re-attributed.
        async with tenant.sessions() as session:
            await session.execute(
                update(Agent).where(Agent.id == legal).values(cost_department_id=tenant.departments["Legal"])
            )
            await restart_walk(session, rewrite=True, since=date.today() - timedelta(days=30))
            await session.commit()
        running = await _call(tenant.admin, metric="traces", group_by="department", period="90d")
        assert (
            running["department_resolution"]["reattribution"]["since"]
            == (date.today() - timedelta(days=30)).isoformat()
        )
        assert any("re-attribution" in caveat for caveat in running["caveats"]), running["caveats"]

        async with tenant.sessions() as session:
            for _ in range(10):
                if (await run_attribution_backfill(session, budget_seconds=600)).completed:
                    break
        after = await _call(tenant.admin, metric="traces", group_by="department", period="90d")
        assert _by_label(after) == {"Legal": 2, "Office": 1}
        assert after["totals"]["trace_count"] == before["totals"]["trace_count"] == 3
        assert after["department_resolution"]["reattribution"] is None
        assert not any("re-attribution" in caveat for caveat in after["caveats"])


async def _walk(tenant: Tenant, *, rewrite: bool = False) -> int:
    """Walk the whole history, asked again first with *rewrite*; the rollup rows changed."""
    from app.services.tracing.attribution_backfill import restart_walk, run_attribution_backfill

    async with tenant.sessions() as session:
        await restart_walk(session, rewrite=rewrite)
        await session.commit()
        changed = 0
        for _ in range(10):
            result = await run_attribution_backfill(session, budget_seconds=600)
            changed += result.rollup_rows
            if result.completed:
                return changed
    raise AssertionError("the walk did not complete")


def _rollup_row(tenant: Tenant, day: date, **values: Any) -> LLMDailyStats:
    """A rollup row of the Legal agent's assignment runs, their person its owner."""
    return LLMDailyStats(
        **{
            "id": uuid.uuid4(),
            "date": day,
            "agent_id": tenant.agents["legal"],
            "model": "m",
            "source": "assignment",
            "attributed_user_id": tenant.owner.id,
            "attribution": "assignment",
            "department_id": tenant.departments["Office"],
            "department_basis": BASIS_OWNER,
            **values,
        }
    )


async def _rollup(tenant: Tenant, day: date) -> list[LLMDailyStats]:
    async with tenant.sessions() as session:
        rows = await session.execute(
            select(LLMDailyStats).where(LLMDailyStats.date == day).order_by(LLMDailyStats.department_basis)
        )
        return list(rows.scalars())


_PURGED_DAY = date(2026, 6, 1)


@pytest.mark.parametrize("held", [False, True], ids=["both rows move", "one row already holds the key"])
async def test_the_rows_of_a_purged_day_reaching_one_key_are_folded(held: bool) -> None:
    from app.services.tracing.latency_histogram import encode_histogram, percentile_from_histogram

    async with _tenant() as tenant:
        first = _rollup_row(
            tenant,
            _PURGED_DAY,
            trace_count=2,
            error_count=1,
            total_input_tokens=10,
            total_output_tokens=5,
            total_cached_input_tokens=3,
            total_cost=0.5,
            avg_duration_ms=100.0,
            p50_duration_ms=100.0,
            p95_duration_ms=100.0,
            duration_histogram=encode_histogram({20: 2}),
            avg_feedback_score=1.0,
        )
        second = _rollup_row(
            tenant,
            _PURGED_DAY,
            department_basis=BASIS_AGENT if held else BASIS_PERSON,
            department_id=tenant.departments["Legal" if held else "Office"],
            department_backfilled=held,
            trace_count=6,
            error_count=0,
            total_input_tokens=30,
            total_output_tokens=7,
            total_cached_input_tokens=1,
            total_cost=0.25,
            avg_duration_ms=300.0,
            p50_duration_ms=300.0,
            p95_duration_ms=300.0,
            duration_histogram=encode_histogram({20: 1, 30: 5}),
        )
        held_id = second.id
        async with tenant.sessions() as session:
            session.add_all([first, second])
            await session.commit()

        assert await _walk(tenant, rewrite=True) == (1 if held else 2)
        [row] = await _rollup(tenant, _PURGED_DAY)
        assert (row.department_id, row.department_basis) == (tenant.departments["Legal"], BASIS_AGENT)
        assert row.department_backfilled
        if held:
            assert row.id == held_id
        assert (row.trace_count, row.error_count) == (8, 1)
        assert (row.total_input_tokens, row.total_output_tokens, row.total_cached_input_tokens) == (40, 12, 4)
        assert float(row.total_cost or 0) == pytest.approx(0.75)
        assert row.avg_duration_ms == pytest.approx(250.0)
        assert row.duration_histogram == encode_histogram({20: 3, 30: 5})
        assert row.p50_duration_ms == pytest.approx(percentile_from_histogram({20: 3, 30: 5}, 0.5))
        assert row.p95_duration_ms == pytest.approx(percentile_from_histogram({20: 3, 30: 5}, 0.95))
        # The row without a score does not dilute the one with it.
        assert row.avg_feedback_score == pytest.approx(1.0)

        # A second walk changes nothing.
        assert await _walk(tenant, rewrite=True) == 0
        [again] = await _rollup(tenant, _PURGED_DAY)
        assert (again.id, again.trace_count, again.total_cost) == (row.id, row.trace_count, row.total_cost)


async def test_a_fold_with_a_row_older_than_the_histogram_stores_none() -> None:
    from app.services.tracing.latency_histogram import encode_histogram

    async with _tenant() as tenant:
        async with tenant.sessions() as session:
            session.add_all(
                [
                    _rollup_row(
                        tenant,
                        _PURGED_DAY,
                        trace_count=1,
                        avg_duration_ms=100.0,
                        p50_duration_ms=100.0,
                        p95_duration_ms=100.0,
                        duration_histogram=encode_histogram({20: 1}),
                    ),
                    _rollup_row(
                        tenant,
                        _PURGED_DAY,
                        department_basis=BASIS_PERSON,
                        trace_count=3,
                        avg_duration_ms=300.0,
                        p50_duration_ms=300.0,
                        p95_duration_ms=500.0,
                    ),
                ]
            )
            await session.commit()
        await _walk(tenant, rewrite=True)
        [row] = await _rollup(tenant, _PURGED_DAY)
        assert (row.avg_duration_ms, row.p50_duration_ms, row.p95_duration_ms) == (250.0, 250.0, 400.0)
        async with tenant.sessions() as session:
            missing = await session.execute(
                select(LLMDailyStats.id).where(LLMDailyStats.duration_histogram.is_(None), LLMDailyStats.id == row.id)
            )
            assert missing.scalar_one_or_none() == row.id


async def test_a_day_with_traces_keeps_its_split_through_a_reattribution() -> None:
    from app.services.trace_storage import aggregate_daily_stats, rebuild_daily_stats

    async with _tenant(cost_departments=False) as tenant:
        started_at = datetime.now(UTC) - timedelta(days=5)
        day = started_at.date()
        legal = tenant.agents["legal"]
        scheduled, by_hand = tenant.runs["legal"]
        await _flush(
            tenant,
            _trace(started_at, agent_id=legal, assignment_run_id=scheduled),
            _trace(started_at, agent_id=legal, assignment_run_id=by_hand),
        )
        async with tenant.sessions() as session:
            assert await aggregate_daily_stats(session, target_date=day) == 2
            # An older purged day in the same walk, whose rows collide.
            session.add_all(
                [
                    _rollup_row(tenant, _PURGED_DAY, trace_count=1),
                    _rollup_row(tenant, _PURGED_DAY, trace_count=1, department_basis=BASIS_PERSON),
                ]
            )
            await session.execute(
                update(Agent).where(Agent.id == legal).values(cost_department_id=tenant.departments["Legal"])
            )
            await session.commit()

        await _walk(tenant, rewrite=True)
        assert [row.trace_count for row in await _rollup(tenant, _PURGED_DAY)] == [2]
        # Not folded while the day waits for its rebuild.
        assert [row.department_basis for row in await _rollup(tenant, day)] == [BASIS_OWNER, BASIS_PERSON]
        async with tenant.sessions() as session:
            assert await rebuild_daily_stats(session, day) == 2
        assert [(row.department_id, row.department_basis) for row in await _rollup(tenant, day)] == [
            (tenant.departments["Legal"], BASIS_AGENT),
            (tenant.departments["Office"], BASIS_PERSON),
        ]


async def test_a_failure_on_a_later_day_keeps_the_days_already_walked(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.tracing import attribution_backfill

    now = datetime.now(UTC)
    today = now.date()
    failing = today - timedelta(days=4)
    stamp_day_rollup = attribution_backfill._stamp_day_rollup
    walked: list[date] = []

    async def _step(session: Any) -> bool:
        return (await attribution_backfill.run_attribution_backfill(session, budget_seconds=600, now=now)).completed

    async def _fails_on_one_day(db: Any, day: date, *args: Any, **kwargs: Any) -> int:
        if kwargs["walked"]:
            if day == failing:
                raise RuntimeError("synthetic failure")
            walked.append(day)
        return await stamp_day_rollup(db, day, *args, **kwargs)

    async with _tenant() as tenant, tenant.sessions() as session:
        session.add(_rollup_row(tenant, today - timedelta(days=6), trace_count=1))
        await session.commit()
        with monkeypatch.context() as patched:
            patched.setattr(attribution_backfill, "_stamp_day_rollup", _fails_on_one_day)
            assert not await _step(session)
            state = await attribution_backfill.backfill_state(session)
            assert state["cursor_date"] == (failing + timedelta(days=1)).isoformat()
            assert state["completed_at"] is None

            # The next run resumes at the day that failed.
            walked.clear()
            failing = date.min
            assert await _step(session)
        assert walked == [today - timedelta(days=offset) for offset in (4, 5, 6)]
        assert (await attribution_backfill.backfill_state(session))["completed_at"] is not None


async def test_a_restart_during_a_step_is_not_written_over(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.tracing import attribution_backfill

    now = datetime.now(UTC)
    today = now.date()
    stamp_day_rollup = attribution_backfill._stamp_day_rollup

    async def _step(session: Any) -> bool:
        return (await attribution_backfill.run_attribution_backfill(session, budget_seconds=600, now=now)).completed

    async with _tenant() as tenant, tenant.sessions() as session:
        session.add(_rollup_row(tenant, today - timedelta(days=5), trace_count=1))
        await session.commit()

        async def _restarted_meanwhile(db: Any, day: date, *args: Any, **kwargs: Any) -> int:
            changed = await stamp_day_rollup(db, day, *args, **kwargs)
            if kwargs["walked"] and day == today - timedelta(days=3):
                async with tenant.sessions() as other:
                    await attribution_backfill.restart_walk(other, rewrite=True)
                    await other.commit()
            return changed

        with monkeypatch.context() as patched:
            patched.setattr(attribution_backfill, "_stamp_day_rollup", _restarted_meanwhile)
            assert not await _step(session)
        state = await attribution_backfill.backfill_state(session)
        assert state["cursor_date"] is None
        assert state["rewrite_requested_at"] is not None
        assert await _step(session)


async def _run_revision(engine: Any, step: Any) -> None:
    def _call_step(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with engine.connect() as conn:
        await conn.run_sync(_call_step)


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("c6349costdept1_rows", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_c6349costdept1_revision_merges_and_restores_the_rollup_grain() -> None:
    revision = _load_revision()
    async with scratch_database("c6349rows", tables=ALL_TABLES, extensions=("vector",)) as db:
        agent_id, user_id = uuid.uuid4(), uuid.uuid4()
        insert = text(
            "INSERT INTO llm_daily_stats (id, date, agent_id, user_id, model, source, trace_count, error_count, "
            "total_input_tokens, total_output_tokens, total_cached_input_tokens, total_cost, attributed_user_id, "
            "attribution, department_basis, department_backfilled) VALUES (:id, :day, :agent, NULL, 'm', "
            "'assignment', :count, 0, 10, 5, 0, :cost, :user, 'assignment', :basis, false)"
        )
        async with db.engine.begin() as conn:
            for basis, count, cost in (("owner", 2, 0.5), ("person", 3, 0.25)):
                await conn.execute(
                    insert,
                    {
                        "id": uuid.uuid4(),
                        "day": date(2026, 12, 1),
                        "agent": agent_id,
                        "count": count,
                        "cost": cost,
                        "user": user_id,
                        "basis": basis,
                    },
                )

        await _run_revision(db.engine, revision.downgrade)
        async with db.engine.connect() as conn:
            rows = (await conn.execute(text("SELECT trace_count, total_cost FROM llm_daily_stats"))).all()
        assert [(row.trace_count, float(row.total_cost)) for row in rows] == [(5, 0.75)]

        await _run_revision(db.engine, revision.upgrade)
        async with db.engine.connect() as conn:
            columns = {
                (row.table_name, row.column_name)
                for row in await conn.execute(
                    text(
                        "SELECT table_name, column_name FROM information_schema.columns "
                        "WHERE column_name IN ('cost_department_id', 'department_basis', 'department_rewrite_from')"
                    )
                )
            }
            grain = (
                await conn.execute(
                    text(
                        "SELECT array_agg(a.attname ORDER BY k.ordinality) FROM pg_constraint c "
                        "JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ordinality) ON true "
                        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum "
                        "WHERE c.conname = 'uq_llm_daily_stats_date_agent_model_source_user'"
                    )
                )
            ).scalar()
        assert columns == {
            ("agents", "cost_department_id"),
            ("fleets", "cost_department_id"),
            ("llm_traces", "department_basis"),
            ("llm_daily_stats", "department_basis"),
            ("trace_attribution_backfill", "department_rewrite_from"),
        }
        assert tuple(grain or ()) == revision._NEW_GRAIN
        # Idempotent: a second upgrade changes nothing.
        await _run_revision(db.engine, revision.upgrade)
