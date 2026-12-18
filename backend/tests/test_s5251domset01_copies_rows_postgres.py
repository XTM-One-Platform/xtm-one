"""The ``s5251domset01`` revision on PostgreSQL, through asyncpg, with rows to copy (#5548).

Its first tests read the SQL text only; on empty tables its ``INSERT ... SELECT``
copies nothing, so a bind asyncpg cannot type was never prepared before production
(#5311). Here the revision runs as ``env.py`` runs it, on profiles holding every
inventory list and domain key: the entries land in order, the settings rows hold
the domain keys, the keys leave the profile, a re-run writes nothing twice, and the
downgrade writes the lists and settings back. Loaded from its file: a migration
keeps meaning what it meant on the day it ran.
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
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "s5251domset01_signals_exposure_policy_cases_settings.py"
)


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("s5251domset01_rows", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()

_PRIMARY_ASSETS = [{"name": " Billing "}, {"name": "Mail", "criticality": "high"}]
_SOFTWARE = [{"product": "nginx", "version": "1.27"}]
_SHIPPED = [{"product": "Acme Agent"}, {"product": "Acme Console"}]
_SETTINGS = {
    "signal_sources": {"github": True},
    "owned_domains": ["acme.example"],
    "prioritization_policy": {"weights": {"epss": 0.4}},
    "case_attention": {"stale_days": 7},
    "ticketing": {"target": "jira"},
}


def _profile() -> dict[str, Any]:
    return {
        "name": "Acme",
        "primary_assets": _PRIMARY_ASSETS,
        "software": _SOFTWARE,
        "shipped_products": _SHIPPED,
        **_SETTINGS,
    }


async def _run_revision(engine: Any, step: Any) -> None:
    """Run *step* as ``env.py`` runs a revision: the migration context owns the
    transaction, which the revision's ``autocommit_block`` commits and reopens."""

    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with engine.connect() as conn:
        await conn.run_sync(_call)


async def _rows(engine: Any, sql: str, **params: Any) -> list[Any]:
    async with engine.connect() as conn:
        return list((await conn.execute(text(sql), params)).all())


async def _table_exists(engine: Any, name: str) -> bool:
    rows = await _rows(
        engine,
        "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n",
        n=name,
    )
    return bool(rows)


async def test_the_revision_copies_the_profile_rows_and_writes_them_back() -> None:
    async with scratch_database("s5251rows", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Acme", role="primary")
            empty = Organization(id=uuid.uuid4(), name="Empty", role="tracked", relationship="customer")
            session.add_all([org, empty])
            await session.flush()
            session.add_all(
                [
                    OrganizationProfileRecord(organization_id=org.id, profile=_profile()),
                    OrganizationProfileRecord(organization_id=empty.id, profile={"name": "Empty", "software": []}),
                ]
            )
            await session.commit()
        # The schema as it was before the revision: the four tables it creates are not there yet.
        async with db.engine.begin() as conn:
            for table in (revision._ENTRIES, *revision.DOMAIN_FIELDS):
                await conn.execute(text(f"DROP TABLE {table}"))

        await _run_revision(db.engine, revision.upgrade)

        entries = await _rows(
            db.engine,
            "SELECT kind, position, name, data FROM inventory_entries WHERE organization_id = :o ORDER BY kind, position",
            o=org.id,
        )
        assert [(k, p, n) for k, p, n, _ in entries] == [
            ("primary_asset", 1, "Billing"),
            ("primary_asset", 2, "Mail"),
            ("shipped_product", 1, "Acme Agent"),
            ("shipped_product", 2, "Acme Console"),
            ("software", 1, "nginx"),
        ]
        assert [d for k, _, _, d in entries if k == "primary_asset"] == _PRIMARY_ASSETS
        settings = {}
        for table in revision.DOMAIN_FIELDS:
            sql = f"SELECT settings FROM {table} WHERE organization_id = :o"  # noqa: S608 - the revision's own table names
            settings[table] = (await _rows(db.engine, sql, o=org.id))[0][0]
        assert settings["signals_settings"] == {k: _SETTINGS[k] for k in ("signal_sources", "owned_domains")}
        assert settings["exposure_policy_settings"] == {"prioritization_policy": _SETTINGS["prioritization_policy"]}
        assert settings["cases_settings"] == {k: _SETTINGS[k] for k in ("case_attention", "ticketing")}
        profiles = dict(await _rows(db.engine, "SELECT organization_id, profile FROM organization_profiles"))
        assert profiles[org.id] == {"name": "Acme"}
        # An empty list leaves the profile too; the organization gets empty settings rows and no entry.
        assert profiles[empty.id] == {"name": "Empty"}
        assert not await _rows(db.engine, "SELECT 1 FROM inventory_entries WHERE organization_id = :o", o=empty.id)

        # A re-run copies nothing twice.
        await _run_revision(db.engine, revision.upgrade)
        assert len(await _rows(db.engine, "SELECT 1 FROM inventory_entries")) == len(entries)
        for table in revision.DOMAIN_FIELDS:
            assert len(await _rows(db.engine, f"SELECT 1 FROM {table}")) == 2  # noqa: S608 - the revision's own table names

        await _run_revision(db.engine, revision.downgrade)
        for table in (revision._ENTRIES, *revision.DOMAIN_FIELDS):
            assert not await _table_exists(db.engine, table)
        profiles = dict(await _rows(db.engine, "SELECT organization_id, profile FROM organization_profiles"))
        assert profiles[org.id] == _profile()
        assert profiles[empty.id] == {"name": "Empty"}


async def test_a_profile_whose_author_is_gone_copies_with_no_author() -> None:
    """The profile's ``author_user_id`` had no foreign key before the revision (``p5187orgprof01``): an author
    deleted since leaves an id ``users`` lacks, which the settings tables' key refuses (#6214)."""
    async with scratch_database("s5251author", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Acme", role="primary")
            session.add(org)
            await session.flush()
            session.add(OrganizationProfileRecord(organization_id=org.id, profile=_profile()))
            await session.commit()
        gone = uuid.uuid4()
        async with db.engine.begin() as conn:
            for table in (revision._ENTRIES, *revision.DOMAIN_FIELDS):
                await conn.execute(text(f"DROP TABLE {table}"))
            # The column as the previous release left it: no key to ``users``.
            await conn.execute(
                text(
                    "ALTER TABLE organization_profiles DROP CONSTRAINT IF EXISTS organization_profiles_author_user_id_fkey"
                )
            )
            await conn.execute(text("UPDATE organization_profiles SET author_user_id = :a"), {"a": gone})

        await _run_revision(db.engine, revision.upgrade)

        for table in revision.DOMAIN_FIELDS:
            sql = f"SELECT author_user_id FROM {table} WHERE organization_id = :o"  # noqa: S608 - the revision's own table names
            assert await _rows(db.engine, sql, o=org.id) == [(None,)], table
