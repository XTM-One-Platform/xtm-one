# SPDX-License-Identifier: Apache-2.0

"""The ``h7389policy1`` revision on PostgreSQL, with saved policies (#7389).

Every policy saved before the upgrade is marked once, so the signals the former rule held are decided again; a
re-run marks nothing, and the downgrade drops the column. Loaded from its file, as ``env.py`` runs it.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.domain_settings import ExposurePolicySettings
from app.models.organization import Organization
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "h7389policy1_add_exposure_policy_signals_due.py"
)


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("h7389policy1_rows", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


async def _run(engine: Any, step: Any) -> None:
    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with engine.connect() as conn:
        await conn.run_sync(_call)


async def _marked(engine: Any) -> list[bool]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT signals_due_at IS NOT NULL FROM exposure_policy_settings"))
        return [row[0] for row in rows.all()]


async def test_the_upgrade_marks_every_saved_policy_once() -> None:
    policy = {"prioritization_policy": {"min_primary_asset_criticality": "medium"}}
    async with scratch_database("h7389rows", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Acme", role="primary")
            session.add(org)
            await session.flush()
            session.add(ExposurePolicySettings(organization_id=org.id, revision=1, settings=policy))
            await session.commit()
        # The schema as it was before the revision.
        async with db.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE exposure_policy_settings DROP COLUMN signals_due_at"))

        await _run(db.engine, revision.upgrade)
        assert await _marked(db.engine) == [True]
        async with db.engine.connect() as conn:
            stored = (await conn.execute(text("SELECT settings FROM exposure_policy_settings"))).scalar_one()
        assert stored == policy

        # Settled since, then run again: nothing is owed a second time.
        async with db.engine.begin() as conn:
            await conn.execute(text("UPDATE exposure_policy_settings SET signals_due_at = NULL"))
        await _run(db.engine, revision.upgrade)
        assert await _marked(db.engine) == [False]

        await _run(db.engine, revision.downgrade)
        async with db.engine.connect() as conn:
            columns = await conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_schema = current_schema() AND table_name = 'exposure_policy_settings'"
                )
            )
            assert "signals_due_at" not in {row[0] for row in columns.all()}
