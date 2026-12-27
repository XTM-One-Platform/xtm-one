"""The ``r6761intr01`` data step (#6761): the runs the platform ended before the column keep their verdict."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, update

from app.services.autonomous import _stale_cleanup_error
from app.services.consult_watchdog import CONSULT_CANCELLED_ERROR, CONSULT_ROLLOUT_ERROR, ConsultCutError
from app.services.orchestration_adapters.assignment import WORKER_GONE_DEAD_LETTER_ERROR

_REVISION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "r6761intr01_add_run_interrupted.py"

#: Every text the platform writes when it ends a run, as an earlier build stored it: words alone.
PLATFORM_TEXTS = (
    str.__str__(CONSULT_ROLLOUT_ERROR),
    str.__str__(CONSULT_CANCELLED_ERROR),
    str(ConsultCutError("child run 1", "its server process is stopping")),
    str.__str__(_stale_cleanup_error("The run sat in 'running' for ~900s.")),
    str.__str__(WORKER_GONE_DEAD_LETTER_ERROR),
)


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("r6761intr01", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_rows_the_platform_ended_are_marked_once() -> None:
    import app.models  # noqa: F401 - registers every mapper on Base.metadata
    from app.models.agent import Agent
    from app.models.agent_delegation import AgentDelegation
    from app.models.assignment import AssignmentRun
    from app.models.user import User
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("runinterrupted6761", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            user = User(
                id=uuid.uuid4(), email=f"u-{uuid.uuid4().hex[:8]}@test.local", full_name="U", hashed_password="x"
            )
            session.add(user)
            await session.flush()
            agent = Agent(id=uuid.uuid4(), name="A", slug=f"a-{uuid.uuid4().hex[:8]}", user_id=user.id)
            session.add(agent)
            await session.flush()

            def run(status: str, error: str | None) -> AssignmentRun:
                return AssignmentRun(id=uuid.uuid4(), agent_id=agent.id, user_id=user.id, status=status, error=error)

            def delegation(error: str) -> AgentDelegation:
                return AgentDelegation(
                    id=uuid.uuid4(),
                    parent_agent_id=agent.id,
                    target_agent_id=agent.id,
                    type="consult",
                    description="d",
                    status="failed",
                    error=error,
                )

            cut = [run("failed", text) for text in PLATFORM_TEXTS]
            others = [run("failed", "boom"), run("failed", None), run("cancelled", PLATFORM_TEXTS[0])]
            cut_delegation, failed_delegation = delegation(PLATFORM_TEXTS[2]), delegation("boom")
            session.add_all([*cut, *others, cut_delegation, failed_delegation])
            await session.commit()
            # As an earlier build left them: no row marked.
            await session.execute(update(AssignmentRun).values(interrupted=False))
            await session.execute(update(AgentDelegation).values(interrupted=False))
            await session.commit()

        async def mark(table: str) -> int:
            out: list[int] = []

            def _call(sync_conn: Any) -> None:
                with Operations.context(MigrationContext.configure(sync_conn)):
                    out.append(revision.mark_interrupted_rows(sync_conn, table, batch_size=2))

            async with db.engine.begin() as conn:
                await conn.run_sync(_call)
            return out[0]

        assert await mark("assignment_runs") == len(PLATFORM_TEXTS)
        assert await mark("agent_delegations") == 1
        async with db.sessions() as session:
            marked = set(
                (await session.execute(select(AssignmentRun.id).where(AssignmentRun.interrupted.is_(True)))).scalars()
            )
            assert marked == {r.id for r in cut}
            assert (
                await session.execute(select(AgentDelegation.id).where(AgentDelegation.interrupted.is_(True)))
            ).scalars().all() == [cut_delegation.id]
        # A re-run finds nothing left to mark.
        assert await mark("assignment_runs") == 0
