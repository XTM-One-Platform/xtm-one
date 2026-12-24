"""The ``h6576mccap01`` revision on PostgreSQL, through asyncpg, with stored settings to move (#6576).

A stored Module Analyst token ceiling equal to its old default takes the new one; a value
an administrator chose, a cleared one, the fleet budget (whose own defaults are the same
numbers) and the dollar ceilings stay. A re-run writes nothing and the downgrade writes the
old defaults back. Loaded from its file: a migration keeps meaning what it meant that day.
"""

from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.platform_settings import PlatformSettings
from app.services.health.settings import HealthModuleAnalystSettings, HealthSettings
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "h6576mccap01_raise_stored_module_check_token_caps.py"
)
_TOKENS = ("cycle_tokens", "day_tokens", "month_tokens")
_OLD = {"cycle_tokens": 80_000, "day_tokens": 500_000, "month_tokens": 10_000_000}


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("h6576mccap01_rows", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


def _stored(**ceilings: Any) -> dict[str, Any]:
    """What saving the settings page stores: the whole model."""
    analyst = HealthModuleAnalystSettings(**{**_OLD, **ceilings})
    return HealthSettings(enabled=True, module_analyst=analyst).model_dump(mode="json")


async def _run_revision(engine: Any, step: Any) -> None:
    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with engine.connect() as conn:
        await conn.run_sync(_call)


async def _migrated(stored: dict[str, Any] | None, *steps: Any) -> Any:
    async with scratch_database(
        "h6576caps", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as db:
        async with db.sessions() as session:
            session.add(PlatformSettings(health_settings=stored))
            await session.commit()
        for step in steps:
            await _run_revision(db.engine, step)
        async with db.sessions() as session:
            return await session.scalar(select(PlatformSettings.health_settings))


def _tokens(settings: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(settings["module_analyst"][key] for key in _TOKENS)


async def test_the_stored_old_defaults_become_the_new_ones_and_nothing_else_moves() -> None:
    before = _stored()
    after = await _migrated(before, revision.upgrade, revision.upgrade)
    current = HealthModuleAnalystSettings()
    assert _tokens(after) == (current.cycle_tokens, current.day_tokens, current.month_tokens)
    # The fleet budget's own 500,000 and 10,000,000, the dollar ceilings and every other field stay.
    assert {**after, "module_analyst": None} == {**before, "module_analyst": None}
    assert {k: v for k, v in after["module_analyst"].items() if k not in _TOKENS} == {
        k: v for k, v in before["module_analyst"].items() if k not in _TOKENS
    }
    assert Decimal(after["module_analyst"]["day_cost_usd"]) == Decimal(4)


async def test_a_value_an_administrator_chose_or_cleared_stays() -> None:
    before = _stored(cycle_tokens=150_000, day_tokens=None)
    after = await _migrated(before, revision.upgrade)
    assert _tokens(after) == (150_000, None, 60_000_000)


@pytest.mark.parametrize("stored", [None, {"enabled": True}, {"module_analyst": {"enabled": False}}])
async def test_settings_without_a_stored_ceiling_are_left_alone(stored: dict[str, Any] | None) -> None:
    assert await _migrated(stored, revision.upgrade) == stored


async def test_the_downgrade_writes_the_old_defaults_back() -> None:
    before = _stored(day_tokens=700_000)
    assert await _migrated(before, revision.upgrade, revision.downgrade) == before
