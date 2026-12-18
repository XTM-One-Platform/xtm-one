"""The ``a5583assetown01`` revision on PostgreSQL with rows to move (#5583).

Rule 9 of dev-docs/reference/migrations-safety.md: a data migration runs on rows.
Asset records and merged assets holding the retired ``owner`` text land on
``asset_owner`` or ``device_user`` by source, a value already on the new field is
kept, the unresolved OpenCRQ and OpenAEV CTEM owner suggestions are deleted and
every other owner row stays; a re-run changes nothing; the downgrade writes the
text back to ``owner``. Loaded from its file: a migration keeps meaning what it
meant on the day it ran.
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "a5583assetown01_split_asset_owner_device_user.py"
)


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("a5583assetown01_rows", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


revision = _load_revision()


async def _run_revision(engine: Any, step: Any) -> None:
    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with engine.connect() as conn:
        await conn.run_sync(_call)


async def _rows(engine: Any, sql: str, **params: Any) -> list[Any]:
    async with engine.connect() as conn:
        return list((await conn.execute(text(sql), params)).all())


async def _record(conn: Any, org: uuid.UUID, source: str, fields: dict[str, Any], owner: str = "") -> uuid.UUID:
    rid = uuid.uuid4()
    await conn.execute(
        text(
            "INSERT INTO organization_asset_records (id, organization_id, source, external_id, name, name_key, "
            "category, criticality, internet_facing, owner, fields) "
            "VALUES (:id, :org, :src, :ext, 'lt-1', 'lt-1', 'host', 'unknown', 'unknown', :owner, CAST(:f AS jsonb))"
        ),
        {"id": rid, "org": org, "src": source, "ext": f"{source}-1", "owner": owner, "f": json.dumps(fields)},
    )
    return rid


async def _owner_row(conn: Any, org: uuid.UUID, by: str, user: uuid.UUID | None = None) -> None:
    await conn.execute(
        text(
            "INSERT INTO organization_asset_owners (id, organization_id, subject_kind, subject_key, owner_user_id, "
            "origin, suggested_by, unresolved) VALUES (:id, :org, 'asset', :key, :user, 'suggestion', :by, 'alice')"
        ),
        {"id": uuid.uuid4(), "org": org, "key": f"k-{by}-{uuid.uuid4().hex[:6]}", "user": user, "by": by},
    )


async def test_the_revision_moves_the_owner_text_and_clears_the_echo_suggestions() -> None:
    async with scratch_database("a5583rows", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Acme", role="primary")
            session.add(org)
            await session.commit()
        async with db.engine.begin() as conn:
            intune = await _record(conn, org.id, "intune", {"owner": "alice"})
            crq = await _record(conn, org.id, "opencrq", {"owner": "alice"}, owner="alice")
            cmdb = await _record(conn, org.id, "servicenow", {"owner": "IT Ops"}, owner="IT Ops")
            kept = await _record(conn, org.id, "manual", {"owner": "old", "asset_owner": "SOC"}, owner="old")
            asset = uuid.uuid4()
            await conn.execute(
                text(
                    "INSERT INTO organization_assets (id, organization_id, canonical_key, name, name_key, fields) "
                    "VALUES (:id, :org, 'ck-1', 'lt-1', 'lt-1', CAST(:f AS jsonb))"
                ),
                {"id": asset, "org": org.id, "f": json.dumps({"owner": {"value": "alice", "source": "intune"}})},
            )
            await _owner_row(conn, org.id, "opencrq")
            await _owner_row(conn, org.id, "openaev")
            await _owner_row(conn, org.id, "servicenow")
            await _owner_row(conn, org.id, "opencrq", user=uuid.uuid4())

        await _run_revision(db.engine, revision.upgrade)

        records = dict(
            await _rows(
                db.engine, "SELECT id, fields FROM organization_asset_records WHERE organization_id = :o", o=org.id
            )
        )
        assert records[intune] == {"device_user": "alice"}
        assert records[crq] == {"asset_owner": "alice"}
        assert records[cmdb] == {"asset_owner": "IT Ops"}
        assert records[kept] == {"asset_owner": "SOC"}
        columns = dict(await _rows(db.engine, "SELECT id, owner FROM organization_asset_records"))
        assert columns[intune] == "" and columns[cmdb] == "IT Ops" and columns[kept] == "SOC"
        merged = (await _rows(db.engine, "SELECT fields FROM organization_assets WHERE id = :a", a=asset))[0][0]
        assert merged == {"device_user": {"value": "alice", "source": "intune"}}
        owners = await _rows(db.engine, "SELECT suggested_by, owner_user_id FROM organization_asset_owners")
        assert sorted((by, user is not None) for by, user in owners) == [("opencrq", True), ("servicenow", False)]

        # A re-run moves nothing twice.
        await _run_revision(db.engine, revision.upgrade)
        again = dict(await _rows(db.engine, "SELECT id, fields FROM organization_asset_records"))
        assert again == records

        await _run_revision(db.engine, revision.downgrade)
        back = dict(await _rows(db.engine, "SELECT id, fields FROM organization_asset_records"))
        assert back[intune]["owner"] == "alice" and back[cmdb]["owner"] == "IT Ops"
        merged = (await _rows(db.engine, "SELECT fields FROM organization_assets WHERE id = :a", a=asset))[0][0]
        assert merged["owner"] == {"value": "alice", "source": "intune"}
