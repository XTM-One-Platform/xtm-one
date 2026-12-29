# SPDX-License-Identifier: Apache-2.0
"""#6320 on PostgreSQL: the score recheck's selection behind a large watchlist held for other reasons.

On ctem.one (21 Dec 2026) 129,500 of 189,000 watchlist rows were ``score_below_policy``: never moved by the recheck,
they stay the oldest, and an oldest-first walk reads the decision of each before it meets a ``score_missing`` row.
The selection as the store writes it uses the partial index, and one run moves a whole batch to the back.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.assets import cve_software as cve
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import gate_clock
from app.services.organization.profile import PrioritizationPolicy
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration

OTHER = 30_000
HELD = 1_200
INSERT = (
    "INSERT INTO ctem_signals (id, organization_id, trigger_path, lens, source_provider, subject_kind,"
    " subject_ref, observed_at, first_seen_at, last_seen_at, seen_count, evidence, decision, dedupe_key, state,"
    " recorded_via, recorded_by, created_at, updated_at)"
    " SELECT gen_random_uuid(), :org, 'new_vulnerability', 'world', 'opencti', 'vulnerability', :ref || (g + 10000),"
    " now(), now(), now(), 1, '{}', json_build_object('reason_code', CAST(:code AS text)), :ref || g, 'watchlist',"
    " 'listener', 'system', now(), now() - CAST(:age AS interval)"
    " FROM generate_series(1, :n) AS g"
)


async def test_the_selection_walks_its_index_and_a_run_moves_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)

    async def unscored(_db: Any, _reader: Any, cves: list[str], **_kw: Any) -> Any:
        return {c: [] for c in cves}, cve.LOOKUP_READ, False

    async def profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(prioritization_policy=PrioritizationPolicy(cvss_min=7.0, epss_min=0.05))

    async def no_reader(_db: Any) -> None:
        return None

    monkeypatch.setattr(cve, "scores_bulk", unscored)
    monkeypatch.setattr(store, "_profile", profile)
    monkeypatch.setattr(store, "default_scenario_reader", no_reader)
    tables = [Base.metadata.tables["ctem_signals"]]
    async with scratch_database("score6320", tables=tables) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.commit()
        async with db.engine.begin() as conn:
            for ref, code, n, age in (
                ("CVE-2025-", "score_below_policy", OTHER, timedelta(days=9)),
                ("CVE-2026-", "score_missing", HELD, timedelta(days=2)),
                ("CVE-2027-", "score_missing", 50, timedelta(hours=1)),
            ):
                await conn.execute(text(INSERT), {"org": org, "ref": ref, "code": code, "n": n, "age": age})
            await conn.execute(text("ANALYZE ctem_signals"))

        cutoff = now - store.SCORE_MISSING_RECHECK_AFTER
        statement = (
            select(CtemSignal)
            .where(*store.score_missing_due_filter(cutoff))
            .order_by(gate_clock.recheck_clock())
            .limit(store.SCORE_MISSING_RECHECK_BATCH)
        )
        dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
        sql = str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
        async with db.engine.connect() as conn:
            plan = "\n".join(row[0] for row in (await conn.execute(text("EXPLAIN " + sql.replace(":", "\\:")))).all())
        assert "ix_ctem_signals_score_recheck" in plan, plan
        assert "Sort" not in plan, plan

        moved = []
        for _run in range(4):
            async with db.sessions() as session:
                moved.append(await store.recheck_score_missing_due(session, now=now))
        # Every due row is reached, a batch a run; the rows held for an hour wait for their day.
        assert moved == [{"unscored": 500}, {"unscored": 500}, {"unscored": 200}, {}]
        async with db.engine.connect() as conn:
            due = "SELECT count(*) FROM ctem_signals WHERE updated_at < :cutoff AND decision ->> 'reason_code' = :code"
            left = await conn.scalar(text(due), {"cutoff": cutoff, "code": "score_missing"})
            other = await conn.scalar(text(due), {"cutoff": cutoff, "code": "score_below_policy"})
        assert (left, other) == (0, OTHER)
