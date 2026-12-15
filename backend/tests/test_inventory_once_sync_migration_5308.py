"""The ``v5308once01`` data step (#5308): the rows of a one-off import get a sync with the schedule Once.

The unit part checks the integrations the revision freezes are the ones an import reads today; the
PostgreSQL part runs the step on a legacy profile (Defender assets with no sync, a typed row, rows
released to people, an asset already synced) and checks only the unsynced integration rows are stamped,
with one Once sync per source, and that a re-run saves nothing.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.services.inventory.platform_import import SECTION_SOURCES
from sqlalchemy import select

_REVISION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "v5308once01_sync_frequency_once.py"
NOW = datetime(2026, 12, 13, 6, 0, tzinfo=UTC)


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("v5308once01", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


def test_the_frozen_sources_are_the_sources_an_import_reads() -> None:
    assert set(revision._ASSET_SOURCES) == set(SECTION_SOURCES["assets"])
    assert set(revision._GROUP_SOURCES) == set(SECTION_SOURCES["asset_groups"])
    assert set(revision._PRIMARY_ASSET_SOURCES) == set(SECTION_SOURCES["primary_assets"])
    assert "manual" not in revision._ASSET_SOURCES + revision._GROUP_SOURCES


def test_the_revision_takes_the_lock_safety_recipe_and_types_its_binds() -> None:
    source = _REVISION.read_text()
    assert "terminate_lock_holders" in source and "set_lock_timeout" in source
    assert "autocommit_block" in source and "_BATCH = 5000" in source


async def _run(engine: Any, step: Any) -> Any:
    out: list[Any] = []

    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            out.append(step())

    async with engine.connect() as conn:
        await conn.run_sync(_call)
    return out[0]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_unsynced_integration_rows_get_one_once_sync_per_source() -> None:
    import app.models  # noqa: F401 - registers every mapper on Base.metadata
    from app.models.organization import Organization
    from app.models.organization_asset_record import OrganizationAssetRecord
    from app.models.organization_profile import (OrganizationContextSync,
                                                 OrganizationProfileRecord)
    from app.models.user import User
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("inventoryonce5308", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            admin = User(
                id=uuid.uuid4(), email=f"a-{uuid.uuid4().hex[:8]}@test.local", full_name="A", hashed_password="x"
            )
            admin.role = "admin"
            session.add_all([org, admin])
            await session.flush()
            existing = OrganizationContextSync(
                section="assets", source="intune", frequency="daily", owner_user_id=admin.id
            )
            session.add(existing)
            await session.flush()

            def record(name: str, source: str, sync_id: str = "") -> OrganizationAssetRecord:
                return OrganizationAssetRecord(
                    organization_id=org.id,
                    source=source,
                    external_id=name,
                    sync_id=sync_id,
                    name=name,
                    name_key=name.lower(),
                    updated_at=NOW,
                )

            session.add_all(
                [
                    record("host-1", "defender"),
                    record("host-2", "defender"),
                    record("host-3", "Defender"),
                    record("typed", "manual"),
                    record("released", "manual"),
                    record("managed", "intune", str(existing.id)),
                    record("agent-row", "agent:inventory bot"),
                ]
            )
            session.add(
                OrganizationProfileRecord(
                    organization_id=org.id,
                    source="import",
                    author_user_id=admin.id,
                    profile={
                        "primary_assets": [
                            {"name": "Payments", "source": "opencrq", "external_id": "p1"},
                            {"name": "Typed", "source": "manual"},
                        ]
                    },
                )
            )
            await session.commit()

        stamped = await _run(db.engine, lambda: revision.stamp_unsynced_rows(_bind(), batch_size=1))
        assert stamped == {"assets:defender": 3, "primary_assets:opencrq": 1}

        async with db.sessions() as session:
            syncs = (
                (
                    await session.execute(
                        select(OrganizationContextSync).where(OrganizationContextSync.frequency == "once")
                    )
                )
                .scalars()
                .all()
            )
            assert sorted((s.section, s.source) for s in syncs) == [
                ("assets", "defender"),
                ("primary_assets", "opencrq"),
            ]
            assert all(s.owner_user_id == admin.id and s.next_run_at is None and not s.remove_gone for s in syncs)
            defender = next(s for s in syncs if s.source == "defender")
            rows = {r.external_id: r for r in (await session.execute(select(OrganizationAssetRecord))).scalars()}
            assert {rows[n].sync_id for n in ("host-1", "host-2", "host-3")} == {str(defender.id)}
            assert rows["host-3"].source == "Defender"
            assert rows["typed"].sync_id == "" and rows["released"].sync_id == ""
            assert rows["agent-row"].sync_id == ""
            assert rows["managed"].sync_id == str(existing.id)
            profile = (await session.execute(select(OrganizationProfileRecord))).scalar_one()
            crq = next(s for s in syncs if s.source == "opencrq")
            assert [p.get("sync_id", "") for p in profile.profile["primary_assets"]] == [str(crq.id), ""]

        # A re-run finds nothing left to stamp and saves no second sync.
        assert await _run(db.engine, lambda: revision.stamp_unsynced_rows(_bind())) == {}


def _bind() -> Any:
    return revision.op.get_bind()
