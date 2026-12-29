# SPDX-License-Identifier: Apache-2.0

"""The c3887evwait1 data migration on PostgreSQL (#3887): the three shapes, a second run, the downgrade."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

import app.models  # noqa: F401 - registers every table
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.services.ctem.cases import case_status as status
from app.services.ctem.repairs import evidence_wait_backfill as backfill
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "c3887evwait1_move_cases_parked_on_evidence.py"
)
_T0 = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


def _load_revision() -> ModuleType:
    spec = importlib.util.spec_from_file_location("c3887evwait1", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(step: Callable[[], None]) -> Callable[[Connection], None]:
    def _call(sync_conn: Connection) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    return _call


@pytest.fixture
async def sessions() -> AsyncIterator[tuple[async_sessionmaker[Any], AsyncEngine]]:
    async with scratch_database(
        "ctem_evwait", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as db:
        yield async_sessionmaker(db.engine, expire_on_commit=False), db.engine


def _case(org_id: uuid.UUID, state: str, *, demo: bool = False) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=org_id,
        title=f"case {state}",
        remediation_kind="upgrade",
        state=state,
        state_since=_T0 - timedelta(days=1),
        demo=demo,
    )


def _event(case: CtemCase, kind: str, to: str, reason: str, at: datetime) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="agent", kind=kind, to_value=to, reason=reason, at=at)


async def _seed(make: async_sessionmaker[Any]) -> dict[str, uuid.UUID]:
    async with make() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        asked = _case(org.id, "analyzing")
        answered = _case(org.id, "waiting_decision")
        gate = _case(org.id, "waiting_decision")
        demo = _case(org.id, "analyzing", demo=True)
        session.add_all([asked, answered, gate, demo])
        await session.flush()
        session.add_all(
            [
                _event(asked, "evidence_request", "open", "Confirm tar on build-01", _T0),
                _event(asked, "evidence_request", "open", "Confirm tar version", _T0 + timedelta(hours=1)),
                _event(answered, "evidence_request", "open", "x", _T0),
                _event(answered, "state", "waiting_decision", f"{status.EVIDENCE_WAIT_LEAD}x", _T0),
                _event(answered, "evidence_request", "answered", "x", _T0 + timedelta(hours=4)),
                _event(gate, "evidence_request", "open", "y", _T0),
                _event(gate, "state", "waiting_decision", "waits on owner at gate ctem.remediation.decision", _T0),
                _event(demo, "evidence_request", "open", "z", _T0),
            ]
        )
        await session.commit()
        return {"asked": asked.id, "answered": answered.id, "gate": gate.id, "demo": demo.id}


async def _states(make: async_sessionmaker[Any], ids: dict[str, uuid.UUID]) -> dict[str, tuple[str, datetime]]:
    async with make() as session:
        rows = (await session.execute(select(CtemCase).where(CtemCase.id.in_(list(ids.values()))))).scalars().all()
        by_id = {row.id: (row.state, row.state_since) for row in rows}
    return {name: by_id[case_id] for name, case_id in ids.items()}


async def _stamped(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return int(
            await conn.scalar(
                text("SELECT count(*) FROM ctem_case_events WHERE kind = 'state' AND evidence = :s"),
                {"s": backfill.STAMP},
            )
            or 0
        )


async def test_the_upgrade_moves_the_parked_cases_once_and_the_downgrade_reverts_them(
    sessions: tuple[async_sessionmaker[Any], AsyncEngine],
) -> None:
    make, engine = sessions
    ids = await _seed(make)
    revision = _load_revision()

    async with engine.connect() as conn:
        await conn.run_sync(_run(revision.upgrade))
        await conn.commit()
    after = await _states(make, ids)
    # Open request in analysis: waits, dated at its oldest open request.
    assert after["asked"][0] == "waiting_decision"
    assert after["asked"][1] == _T0
    # Parked by an evidence wait, all answered: back to analysis at the last answer.
    assert after["answered"] == ("analyzing", _T0 + timedelta(hours=4))
    # Waiting on a gate, and a demo case: untouched.
    assert after["gate"][0] == "waiting_decision" and after["gate"][1] == _T0 - timedelta(days=1)
    assert after["demo"][0] == "analyzing"
    assert await _stamped(engine) == 2

    # A second run moves nothing.
    async with engine.connect() as conn:
        await conn.run_sync(_run(revision.upgrade))
        await conn.commit()
    assert await _states(make, ids) == after
    assert await _stamped(engine) == 2

    # The downgrade reverts exactly its moves.
    async with engine.connect() as conn:
        await conn.run_sync(_run(revision.downgrade))
        await conn.commit()
    reverted = await _states(make, ids)
    assert reverted["asked"][0] == "analyzing" and reverted["answered"][0] == "waiting_decision"
    assert await _stamped(engine) == 0
