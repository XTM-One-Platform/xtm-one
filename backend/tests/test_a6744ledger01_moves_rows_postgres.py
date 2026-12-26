# SPDX-License-Identifier: Apache-2.0

"""The ``a6744ledger01`` revision on PostgreSQL, with accepted risks to move (#6744).

It runs as ``env.py`` runs it on a schema without the ledger: each readable line of the policy becomes one entry and
leaves the settings, a line that cannot be read stays, a re-run writes nothing twice, the downgrade writes the lines
back. Loaded from its file: a migration keeps meaning what it meant on the day it ran.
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

_FILE = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "a6744ledger01_add_ctem_accepted_risks.py"
_CVE = {"subject": "cve-2026-1001 ", "scope": "", "owner": "Security", "expires_on": "2027-03-12", "reason": "why"}
_GROUP = {"subject": "Example Server", "scope": "Laptops", "owner": "IT", "expires_on": "2027-01-31", "reason": ""}
_UNREAD = {"subject": "Example", "scope": "", "owner": "IT", "expires_on": "soon", "reason": ""}
_INDEXES = "SELECT indexname, indexdef FROM pg_indexes WHERE indexdef LIKE '%accepted%' ORDER BY indexname"
_RULE = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_ctem_cases_accepted_risk_complete'"
_COLUMNS = (
    "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
    " WHERE table_name = 'ctem_accepted_risks' ORDER BY column_name"
)


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("a6744ledger01", _FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


async def _run(engine: Any, step: Any) -> None:
    def call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with engine.connect() as conn:
        await conn.run_sync(call)


async def _rows(engine: Any, sql: str) -> list[tuple[Any, ...]]:
    async with engine.connect() as conn:
        return [tuple(row) for row in (await conn.execute(text(sql))).all()]


async def test_the_revision_moves_the_accepted_risks_of_the_policy_and_writes_them_back() -> None:
    async with scratch_database("a6744rows", tables=ALL_TABLES, extensions=("vector",)) as db:
        one, two, none = (uuid.uuid4() for _ in range(3))
        async with db.sessions() as session:
            session.add(Organization(id=one, name="One", role="primary"))
            for org, name in ((two, "Two"), (none, "None")):
                session.add(Organization(id=org, name=name, role="tracked", relationship="customer"))
            await session.flush()
            for org, lines in ((one, [_CVE, _GROUP]), (two, [_CVE, _UNREAD]), (none, None)):
                policy = {"cvss_min": 7.0, **({"accepted_risks": lines} if lines is not None else {})}
                session.add(ExposurePolicySettings(organization_id=org, settings={"prioritization_policy": policy}))
            await session.commit()
        declared = [await _rows(db.engine, sql) for sql in (_INDEXES, _RULE, _COLUMNS)]
        async with db.engine.begin() as conn:
            await conn.execute(text("DROP TABLE ctem_accepted_risks"))
            await conn.execute(text("DROP INDEX ix_ctem_signals_accepted_hold"))

        entries = (
            "SELECT r.title, r.covers, r.owner_name, r.reason, r.accepted_via,"
            " to_char(r.expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'), r.recheck_at = r.expires_at"
            " FROM ctem_accepted_risks r JOIN organizations o ON o.id = r.organization_id"
            " WHERE o.name = 'One' ORDER BY r.title COLLATE \"C\""
        )
        for _ in range(2):  # The second run writes nothing twice.
            await _run(db.engine, revision.upgrade)
            assert await _rows(db.engine, entries) == [
                (
                    "Example Server",
                    [{"cves": [], "subjects": [["named", "Example Server"]], "where": "place", "names": ["Laptops"]}],
                    "IT", "", "policy", "2027-01-31 23:59:59", True,
                ),
                (
                    "cve-2026-1001",
                    [{"cves": ["CVE-2026-1001"], "subjects": [], "where": "everywhere", "names": []}],
                    "Security", "why", "policy", "2027-03-12 23:59:59", True,
                ),
            ]  # fmt: skip
            assert await _rows(db.engine, "SELECT count(*) FROM ctem_accepted_risks") == [(3,)]
        # The schema the revision builds is the one the models declare.
        assert [await _rows(db.engine, sql) for sql in (_INDEXES, _RULE, _COLUMNS)] == declared

        left = "SELECT organization_id, settings #> '{prioritization_policy}' FROM exposure_policy_settings"
        assert dict(await _rows(db.engine, left)) == {
            one: {"cvss_min": 7.0},
            two: {"cvss_min": 7.0, "accepted_risks": [_CVE, _UNREAD]},
            none: {"cvss_min": 7.0},
        }

        await _run(db.engine, revision.downgrade)
        back = dict(await _rows(db.engine, left))[one]["accepted_risks"]
        assert {(line["subject"], line["scope"], line["owner"], line["expires_on"]) for line in back} == {
            ("cve-2026-1001", "", "Security", "2027-03-12"),
            ("Example Server", "Laptops", "IT", "2027-01-31"),
        }
        assert await _rows(db.engine, "SELECT to_regclass('ctem_accepted_risks')") == [(None,)]
        assert "accepted_until IS NOT NULL" in (await _rows(db.engine, _RULE))[0][0]
