# SPDX-License-Identifier: Apache-2.0

"""#5043: the primary organization exists out of the box, never gated on the organization context."""

from __future__ import annotations

import importlib.util
import logging
import pathlib
import uuid
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.services import organizations as orgs

_MIGRATION = next((pathlib.Path(__file__).resolve().parents[1] / "alembic/versions").glob("s5043primaryorg1_*.py"))


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location(_MIGRATION.stem, _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: A session the stubbed reads never touch.
_DB: Any = object()


async def test_primary_for_signal_returns_the_existing_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = SimpleNamespace(id=uuid.uuid4(), name="Acme")

    async def get_primary(_db: Any) -> Any:
        return existing

    async def must_not_create(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("an existing primary is never re-created")

    monkeypatch.setattr(orgs, "get_primary", get_primary)
    monkeypatch.setattr(orgs, "ensure_primary", must_not_create)
    got: Any = await orgs.primary_for_signal(_DB, "test")
    assert got is existing


async def test_primary_for_signal_creates_the_primary_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    created = SimpleNamespace(id=uuid.uuid4(), name=orgs.DEFAULT_PRIMARY_NAME)

    async def get_primary(_db: Any) -> Any:
        return None

    async def ensure_primary(_db: Any, **_k: Any) -> Any:
        return created

    monkeypatch.setattr(orgs, "get_primary", get_primary)
    monkeypatch.setattr(orgs, "ensure_primary", ensure_primary)
    got: Any = await orgs.primary_for_signal(_DB, "test")
    assert got is created


async def test_primary_for_signal_logs_a_warning_with_the_source_when_it_cannot(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(_db: Any) -> Any:
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(orgs, "get_primary", broken)
    with caplog.at_level(logging.WARNING, logger=orgs.__name__):
        assert await orgs.primary_for_signal(_DB, "a wiz issue.created delivery") is None
    [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "a wiz issue.created delivery" in record.getMessage()
    assert "database unreachable" in record.getMessage()


async def test_rename_refuses_an_empty_or_too_long_name() -> None:
    with pytest.raises(ValueError, match="cannot be empty"):
        await orgs.rename_primary(_DB, "   ")
    with pytest.raises(ValueError, match="200"):
        await orgs.rename_primary(_DB, "a" * 201)


def test_the_default_name_is_neutral() -> None:
    assert orgs.DEFAULT_PRIMARY_NAME == "My organization"
    assert _load_migration().DEFAULT_NAME == orgs.DEFAULT_PRIMARY_NAME


def test_the_migration_chains_on_the_inbox_lane_head() -> None:
    migration = _load_migration()
    assert migration.revision == "s5043primaryorg1"
    assert migration.down_revision == "s4973inboxlane1"


def _tables() -> list[Any]:
    from typing import cast

    from sqlalchemy import Table

    from app.models.ctem_signal import CtemSignal
    from app.models.ticket_behaviors import TicketBehavior
    from tests.scratch_database import with_referenced_tables

    # #5258: ensure_primary seeds the organization's Default ticket behaviour.
    return with_referenced_tables(
        [
            cast(Table, CtemSignal.__table__),
            cast(Table, Organization.__table__),
            cast(Table, TicketBehavior.__table__),
        ]
    )


@pytest.mark.integration
async def test_ensure_primary_and_rename_on_a_clean_database() -> None:
    from tests.scratch_database import scratch_database

    async with scratch_database("primaryorg5043", tables=_tables()) as db:
        async with db.sessions() as session:
            first = await orgs.ensure_primary(session)
            await session.commit()
            assert first.name == orgs.DEFAULT_PRIMARY_NAME
        async with db.sessions() as session:
            again = await orgs.ensure_primary(session, name="ignored")
            assert again.id == first.id and again.name == orgs.DEFAULT_PRIMARY_NAME
            renamed = await orgs.rename_primary(session, "  Acme  ")
            await session.commit()
            assert renamed.id == first.id
        async with db.sessions() as session:
            rows = (await session.execute(select(Organization).where(Organization.role == "primary"))).scalars().all()
            assert [(r.id, r.name) for r in rows] == [(first.id, "Acme")]


@pytest.mark.integration
async def test_the_migration_creates_the_primary_once_and_the_downgrade_removes_only_its_row() -> None:
    from tests.scratch_database import scratch_database

    migration = _load_migration()
    async with scratch_database("primaryorgmig5043", tables=_tables()) as db:
        engine = db.sessions.kw["bind"]
        async with engine.connect() as conn:
            assert await conn.run_sync(migration.create_primary) is True
            assert await conn.run_sync(migration.create_primary) is False  # idempotent
            await conn.commit()
            count = (await conn.execute(text("SELECT count(*) FROM organizations WHERE role = 'primary'"))).scalar()
            assert count == 1
            assert await conn.run_sync(migration.remove_primary) is True
            assert await conn.run_sync(migration.remove_primary) is False
            await conn.commit()
            assert (await conn.execute(text("SELECT count(*) FROM organizations"))).scalar() == 0


@pytest.mark.integration
async def test_the_migration_leaves_an_existing_primary_untouched() -> None:
    from tests.scratch_database import scratch_database

    migration = _load_migration()
    async with scratch_database("primaryorgkeep5043", tables=_tables()) as db:
        async with db.sessions() as session:
            kept = Organization(id=uuid.uuid4(), name="Acme", role="primary", criticality="critical")
            session.add(kept)
            await session.commit()
        engine = db.sessions.kw["bind"]
        async with engine.connect() as conn:
            assert await conn.run_sync(migration.create_primary) is False
            assert await conn.run_sync(migration.remove_primary) is False
            await conn.commit()
            rows = (await conn.execute(text("SELECT id, name FROM organizations"))).all()
        assert [(r[0], r[1]) for r in rows] == [(kept.id, "Acme")]


@pytest.mark.integration
async def test_the_downgrade_keeps_a_primary_that_already_holds_signals() -> None:
    from app.models.ctem_signal import CtemSignal
    from tests.scratch_database import scratch_database

    migration = _load_migration()
    async with scratch_database("primaryorgheld5043", tables=_tables()) as db:
        engine = db.sessions.kw["bind"]
        async with engine.connect() as conn:
            await conn.run_sync(migration.create_primary)
            await conn.commit()
        async with db.sessions() as session:
            session.add(
                CtemSignal(
                    id=uuid.uuid4(),
                    organization_id=uuid.UUID(migration.PRIMARY_ID),
                    trigger_path="new_vulnerability",
                    lens="inside",
                    source_provider="opencti",
                    subject_kind="vulnerability",
                    subject_ref="CVE-2026-5043",
                    evidence={},
                    dedupe_key="new_vulnerability:opencti:5043",
                    recorded_via="listener",
                    recorded_by="system",
                )
            )
            await session.commit()
        async with engine.connect() as conn:
            assert await conn.run_sync(migration.remove_primary) is False
            await conn.commit()
            assert (await conn.execute(text("SELECT count(*) FROM organizations"))).scalar() == 1
