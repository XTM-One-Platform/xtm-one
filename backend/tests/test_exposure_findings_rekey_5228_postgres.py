"""#5228 migration ``f5228sev01`` on PostgreSQL: the ``REKEY`` batches against the real unique constraint.

Two Prisma Cloud rows of one ``path|account`` asset, one policy on two resources, become two keys; two rows that
would take one key in the same batch never abort the batch on ``uq_exposure_findings_source_asset_finding``; a
row whose new key is already held is left; a second pass changes nothing.
"""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.core.database import Base
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.scratch_database import (ScratchDatabase, scratch_database,
                                    with_referenced_tables)

pytestmark = pytest.mark.integration

ASSET = "new_exposure|acc-1"


def _migration() -> ModuleType:
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "f5228sev01_findings_policy_key_severity_scale.py"
    )
    spec = importlib.util.spec_from_file_location("m5228_pg", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@asynccontextmanager
async def _database() -> AsyncIterator[ScratchDatabase]:
    tables = with_referenced_tables([Base.metadata.tables["exposure_findings"], Base.metadata.tables["ctem_signals"]])
    async with scratch_database("rekey5228", tables=tables) as db:
        yield db


async def _seed(db: ScratchDatabase, rows: list[tuple[str, str, str]]) -> uuid.UUID:
    """One organization; per ``(external id, stored key, policy id)`` a finding and the signal that kept its policy."""
    org = uuid.uuid4()
    async with db.sessions() as session:
        session.add(Organization(id=org, name="A", role="primary", relationship=None))
        await session.flush()
        for external_id, key, policy in rows:
            session.add(
                ExposureFinding(
                    organization_id=org,
                    source_provider="prisma_cloud",
                    integration_id="int-1",
                    asset_key=ASSET,
                    finding_key=key,
                    kind="misconfiguration",
                    external_id=external_id,
                )
            )
            session.add(
                CtemSignal(
                    organization_id=org,
                    trigger_path="new_exposure",
                    lens="inside",
                    source_provider="prisma_cloud",
                    source_external_id=external_id,
                    subject_kind="asset",
                    subject_ref=key,
                    evidence={"policy_id": policy},
                    dedupe_key=f"prisma_cloud:{external_id}",
                    recorded_via="listener",
                    recorded_by="system",
                )
            )
        await session.commit()
    return org


async def _rekey(engine: AsyncEngine, module: ModuleType, batch: int = 5000) -> int:
    params: dict[str, Any] = {"prefix": module.CHECK_PREFIX, "key_max": module.KEY_MAX, "provider": module.PROVIDER}
    total = 0
    async with engine.connect() as conn:
        while True:
            updated = (await conn.execute(module.REKEY, {**params, "batch": batch})).rowcount
            await conn.commit()
            if not updated:
                return total
            total += updated


async def _keys(db: ScratchDatabase) -> dict[str, str]:
    async with db.sessions() as session:
        rows = (await session.execute(select(ExposureFinding.external_id, ExposureFinding.finding_key))).all()
    return {str(e): k for e, k in rows}


async def test_one_policy_on_two_resources_of_one_asset_is_two_keys() -> None:
    module = _migration()
    async with _database() as db:
        await _seed(db, [("acc-1:P-1", "web-sg", "pol-ssh"), ("acc-1:P-2", "db-sg", "pol-ssh")])
        assert await _rekey(db.engine, module) == 2
        assert await _keys(db) == {"acc-1:P-1": "check:pol-ssh@web-sg", "acc-1:P-2": "check:pol-ssh@db-sg"}


async def test_two_rows_taking_one_key_in_one_batch_never_abort_it() -> None:
    module = _migration()
    async with _database() as db:
        # Two long resource keys that differ past the column's 300 characters once the policy is put in front.
        long_a, long_b = "r" * 299 + "a", "r" * 299 + "b"
        await _seed(db, [("acc-1:P-1", long_a, "pol-ssh"), ("acc-1:P-2", long_b, "pol-ssh")])
        assert await _rekey(db.engine, module) == 1
        keys = await _keys(db)
        new_key = ("check:pol-ssh@" + "r" * 300)[:300]
        assert sorted(keys.values()) == sorted([new_key, long_b if keys["acc-1:P-1"] == new_key else long_a])


async def test_a_key_already_held_is_left_and_a_second_pass_changes_nothing() -> None:
    module = _migration()
    async with _database() as db:
        await _seed(
            db,
            [
                ("acc-1:P-1", "check:pol-ssh@web-sg", "pol-ssh"),
                ("acc-1:P-2", "web-sg", "pol-ssh"),
                ("acc-1:P-3", "db-sg", "pol-rdp"),
            ],
        )
        assert await _rekey(db.engine, module, batch=1) == 1
        assert await _keys(db) == {
            "acc-1:P-1": "check:pol-ssh@web-sg",
            "acc-1:P-2": "web-sg",
            "acc-1:P-3": "check:pol-rdp@db-sg",
        }
        assert await _rekey(db.engine, module) == 0
