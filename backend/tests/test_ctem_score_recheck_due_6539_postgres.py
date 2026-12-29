# SPDX-License-Identifier: Apache-2.0
"""#6539 on PostgreSQL: what the score recheck selects, on the clock a re-sighting never moves."""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.ctem_signal import SCORES_DUE_KEY, CtemSignal
from app.models.organization import Organization
from app.services.ctem.scoping import scope_gate_store as store
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "s6539scorei1_ctem_signals_score_recheck_index.py"
)
_INDEXES = text("SELECT indexname, indexdef FROM pg_indexes WHERE indexname LIKE 'ix_ctem_signals_score%'")


async def test_a_hold_seen_every_hour_and_a_verdict_marked_due_are_selected() -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=2)
    due = {SCORES_DUE_KEY: now.isoformat()}

    def signal(org: uuid.UUID, ref: str, reason: str, attempted: datetime | None, **kw: Any) -> CtemSignal:
        extra = kw.pop("extra", {})
        return CtemSignal(
            organization_id=org,
            trigger_path=kw.pop("path", "new_vulnerability"),
            lens="world",
            source_provider="microsoft_defender",
            subject_kind="vulnerability",
            subject_ref=ref,
            dedupe_key=ref,
            state=kw.pop("state", "watchlist"),
            decision={"reason_code": reason, **extra},
            recorded_via="listener",
            recorded_by="system",
            # Seen a moment ago: every sighting moves ``updated_at``.
            updated_at=now,
            gate_attempted_at=attempted,
            **kw,
        )

    async with scratch_database("score6539", tables=[Base.metadata.tables["ctem_signals"]]) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.commit()
            session.add_all(
                [
                    signal(org, "held-seen-hourly", "score_missing", old),
                    signal(org, "held-today", "score_missing", now),
                    signal(org, "scored", "score_below_policy", old),
                    signal(org, "scored-due", "score_below_policy", old, extra=due),
                    signal(org, "threat-due", "score_below_policy", old, extra=due, path="relevant_threat"),
                    signal(org, "threat-held", "score_missing", old, path="relevant_threat"),
                    signal(org, "due-read-today", "score_below_policy", now, extra=due),
                ]
            )
            await session.commit()
            picked = select(CtemSignal.subject_ref).where(
                *store.score_missing_due_filter(now - store.SCORE_MISSING_RECHECK_AFTER)
            )
            found = set((await session.execute(picked)).scalars())
            definition = await session.scalar(
                text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_ctem_signals_score_recheck'")
            )
        assert found == {"held-seen-hourly", "scored-due", "threat-due"}
        assert definition is not None and "gate_attempted_at" in definition


async def test_the_revision_swaps_the_indexes_both_ways_and_builds_what_the_model_declares() -> None:
    spec = importlib.util.spec_from_file_location("s6539scorei1", _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    def run(sync_conn: Any, step: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with scratch_database("score6539mig", tables=[Base.metadata.tables["ctem_signals"]]) as db:

        async def after(step: Any = None) -> dict[str, str]:
            async with db.engine.connect() as conn:
                if step is not None:
                    await conn.run_sync(run, step)
                return {name: definition for name, definition in (await conn.execute(_INDEXES)).all()}

        declared = await after()
        assert set(declared) == {"ix_ctem_signals_score_recheck"}
        assert set(await after(revision.downgrade)) == {"ix_ctem_signals_score_missing"}
        assert await after(revision.upgrade) == declared
        assert await after(revision.upgrade) == declared  # idempotent
