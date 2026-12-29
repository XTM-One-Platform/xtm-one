# SPDX-License-Identifier: Apache-2.0
"""#6628 on PostgreSQL: what the parked recheck selects, decides and leaves owed.

- a row is done once a decision was taken on a profile read since the last save, never because ``updated_at`` moved:
  a cut row, and one whose decision the gate kept, go behind the others and are still owed;
- an OpenCRQ outage settles no signal whose outcome its risk scenarios could change; it is decided when OpenCRQ
  answers again. The others are decided meanwhile, and so is every row when OpenCRQ is not connected at all;
- a row decided on a kept profile older than the last save is still owed, and waits for a newer copy;
- the revision builds the index the model declares, and the selection reads it.
"""

from __future__ import annotations

import asyncio
import importlib.util
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.scoping import parked_recheck
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import opencrq_primary_assets
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

READER = uuid.uuid4()
#: In the inventory with a criticality of its own, one below the scope threshold (a risk scenario may lift it), and
#: one the inventory does not hold.
HIGH, LOW, UNKNOWN = "vpn.example.com", "app.example.com", "other.example.net"
ANSWER = gate.ScenarioIndex(
    connected=True,
    note="",
    by_asset_name={LOW: [gate.RiskScenarioRef(id="rs1", name="Data theft", criticality="critical")]},
)
OUTAGE = gate.ScenarioIndex(note="OpenCRQ not read: 503", unanswered=True)
PARTIAL = gate.ScenarioIndex(connected=True, note="read in part", unanswered=True)
_REVISION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "p6628parked1_ctem_signals_parked_index.py"


class _World:
    def __init__(self, sessions: Any, org: uuid.UUID, now: datetime) -> None:
        self.sessions, self.org, self.now = sessions, org, now
        self.shared: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self.index = ANSWER
        self.reading: asyncio.Event | None = None
        self.connection: Any = ("https://crq.test", {})
        self.refreshed = 0

    async def run(self, after: float = 0.0, seconds: float = 20.0) -> dict[str, int]:
        """One pass *after* seconds, in a session of its own, on the kept reads."""
        with store.shared_reads(self.shared):
            async with self.sessions() as session:
                counts = await parked_recheck.recheck_parked(
                    session, now=self.now + timedelta(seconds=after), deadline=time.monotonic() + seconds
                )
                await session.commit()
                return counts

    async def owed(self) -> int | None:
        async with self.sessions() as session:
            return await store.count_parked_owed(session)

    async def rows(self) -> dict[str, Any]:
        async with self.sessions() as session:
            return {row.subject_ref: row for row in (await session.execute(select(CtemSignal))).scalars()}


def _signal(org: uuid.UUID, ref: str, decided: datetime) -> CtemSignal:
    return CtemSignal(
        organization_id=org,
        trigger_path="surface_drift",
        lens="outside",
        source_provider="shodan",
        subject_kind="asset",
        subject_ref=ref,
        dedupe_key=ref,
        state="to_validate",
        decision={"reason_code": "subject_unresolved", "decided_at": decided.isoformat()},
        recorded_via="listener",
        recorded_by="system",
        updated_at=decided,
        gate_attempted_at=decided,
    )


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    now = datetime.now(UTC)
    async with scratch_database("parked6628", tables=ALL_TABLES, extensions=("vector",)) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.flush()
            session.add(
                OrganizationProfileRecord(
                    organization_id=org,
                    revision=2,
                    profile={},
                    source="form",
                    created_at=now - timedelta(days=9),
                    updated_at=now - timedelta(hours=1),
                )
            )
            session.add_all(
                _signal(org, ref, now - timedelta(days=2, minutes=-minute))
                for minute, ref in enumerate((HIGH, LOW, UNKNOWN))
            )
            await session.commit()
        built = _World(db.sessions, org, now)

        async def profile(_db: Any, _org: Any) -> Any:
            assets = [{"name": HIGH, "criticality": "high"}, {"name": LOW, "criticality": "low"}]
            return oc.parse_profile({"assets_exposure": assets})

        async def reader(_db: Any) -> uuid.UUID:
            return READER

        async def connection(_db: Any, _user: str) -> Any:
            return built.connection

        async def index(_url: str, _headers: Any) -> gate.ScenarioIndex:
            if built.reading is not None:
                await built.reading.wait()
            return built.index

        async def refresh() -> None:
            built.refreshed += 1

        monkeypatch.setattr(store, "_profile", profile)
        monkeypatch.setattr(store, "default_scenario_reader", reader)
        monkeypatch.setattr(store, "_scenario_index", index)
        monkeypatch.setattr(opencrq_primary_assets, "_opencrq_connection", connection)
        monkeypatch.setattr("app.services.ctem.scoping.gate_reads.refresh_gate_reads", refresh)
        monkeypatch.setattr(store, "PARKED_SCENARIO_WAIT_SECONDS", 0.5)
        monkeypatch.setattr(store, "_parked_reached", [None])
        monkeypatch.setattr(store, "_parked_rest", [0.0, 0.0])
        yield built
        for task in store._SCENARIO_READS.values():
            task.cancel()
        store._SCENARIO_READS.clear()


@pytest.mark.parametrize("answer", [OUTAGE, PARTIAL], ids=["outage", "partial"])
async def test_an_opencrq_outage_settles_no_signal_that_depends_on_it(world: _World, answer: Any) -> None:
    world.index = answer
    assert await world.owed() == 3
    assert await world.run() == {"confirmed": 1, store.SCENARIOS_UNANSWERED: 1, "to_validate": 1}
    held = (await world.rows())[LOW]
    assert held.state == "to_validate" and held.decision["reason_code"] == "subject_unresolved"
    assert await world.owed() == 1
    # Not again at once, then decided with the scenarios once OpenCRQ answers.
    assert await world.run(after=10) == {}
    world.index = ANSWER
    assert await world.run(after=200) == {"confirmed": 1}
    assert (await world.rows())[LOW].decision["scope"]["risk_scenarios"] == [{"id": "rs1", "name": "Data theft"}]
    assert await world.owed() == 0


async def test_with_no_opencrq_connection_every_row_is_decided(world: _World) -> None:
    world.connection = "no OpenCRQ connection"
    assert await world.run() == {"confirmed": 1, "watchlist": 1, "to_validate": 1}
    assert await world.owed() == 0


async def test_a_scenario_read_longer_than_the_pass_serves_the_next_one(world: _World) -> None:
    world.reading = asyncio.Event()
    assert await world.run() == {"confirmed": 1, store.SCENARIOS_UNANSWERED: 1, "to_validate": 1}
    [task] = store._SCENARIO_READS.values()
    world.reading.set()
    await task
    assert await world.run(after=200) == {"confirmed": 1}
    assert await world.owed() == 0


@pytest.mark.parametrize("slow", ["wait", "statement"])
async def test_a_cut_row_and_a_kept_decision_go_behind_and_are_still_owed(
    world: _World, monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    real = store.evaluate

    async def evaluate(db: Any, row: Any, **kw: Any) -> Any:
        if row.subject_ref == HIGH and slow == "wait":
            await asyncio.sleep(60)
        if row.subject_ref == HIGH:
            # #6831: past the row's limit while PostgreSQL answers: the session, and the other rows, go on.
            await db.execute(text("SELECT pg_sleep(1)"))
            await real(db, row, **kw)
        if row.subject_ref == LOW:
            return None
        return await real(db, row, **kw)

    monkeypatch.setattr(store, "evaluate", evaluate)
    monkeypatch.setattr(store, "LOOKUP_RETRY_ROW_SECONDS", 0.2)
    # The first row alone is cut: a slow server never cuts the others.
    limits = iter([0.2])
    monkeypatch.setattr(store, "_row_limit", lambda _row, _deadline: next(limits, 30.0))
    started = time.monotonic()
    assert await world.run() == {"deferred": 1, store.KEPT_DECISION: 1, "to_validate": 1}
    assert time.monotonic() - started < 15
    rows = await world.rows()
    for ref in (HIGH, LOW):
        assert rows[ref].decision["reason_code"] == "subject_unresolved"
        assert "lookup_attempts" not in rows[ref].decision
        assert rows[ref].gate_attempted_at == world.now
    assert await world.owed() == 2
    monkeypatch.setattr(store, "evaluate", real)
    assert await world.run(after=200) == {"confirmed": 2}
    assert await world.owed() == 0


async def test_a_row_decided_on_an_older_kept_profile_waits_for_a_newer_copy(world: _World) -> None:
    # A profile saved 90 s ago, the kept copy read 200 s ago: the rows are decided on it once, and still owed.
    async with world.sessions() as session:
        record = (await session.execute(select(OrganizationProfileRecord))).scalar_one()
        record.updated_at = world.now - timedelta(seconds=90)
        await session.commit()
        kept = await store._profile(session, world.org)
    world.shared[("profile", world.org)] = (time.monotonic() - 200, kept)
    assert await world.run() == {"confirmed": 2, "to_validate": 1}
    assert world.refreshed == 1
    # The confirmed ones left the parked signals; the other waits for the newer copy.
    assert await world.owed() == 1
    assert await world.run(after=200) == {}
    world.shared[("profile", world.org)] = (time.monotonic(), kept)
    world.shared.pop(("links", world.org))
    assert await world.run(after=200) == {"to_validate": 1}
    assert await world.owed() == 0


async def test_the_revision_builds_the_index_the_model_declares_and_the_selection_reads_it() -> None:
    spec = importlib.util.spec_from_file_location("p6628parked1", _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    tables = [Base.metadata.tables[name] for name in ("ctem_signals", "organization_profiles")]

    def run(sync_conn: Any, step: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with scratch_database("parked6628mig", tables=tables) as db:

        async def after(step: Any = None) -> str | None:
            async with db.engine.connect() as conn:
                if step is not None:
                    await conn.run_sync(run, step)
                definition = text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_ctem_signals_parked'")
                found: str | None = await conn.scalar(definition)
                return found

        declared = await after()
        assert declared is not None and "profile_read_at" in declared
        assert await after(revision.downgrade) is None
        assert await after(revision.upgrade) == declared
        assert await after(revision.upgrade) == declared  # idempotent
        statement = store._parked_select(datetime.now(UTC), 50, copies={})
        sql = str(statement.compile(db.engine, compile_kwargs={"literal_binds": True}))
        async with db.sessions() as session:
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join((await session.execute(text(f"EXPLAIN {sql}".replace(":", "\\:")))).scalars())
        assert "ix_ctem_signals_parked" in plan
