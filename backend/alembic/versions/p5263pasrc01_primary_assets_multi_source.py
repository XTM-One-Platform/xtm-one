"""primary assets as inventory entities, one record per source (#5263)

Adds ``inventory_primary_assets`` (one merged primary asset per name within an
organization, stable id, its ``sources``) and ``inventory_primary_asset_records``
(what each source says about it: ``source``, ``external_id``, ``sync_id``,
``fields``), ``models/inventory_primary_assets.py``.

Each organization's primary assets (``inventory_entries`` rows of kind
``primary_asset``, #5251 S4b) become records, in their list order, merged by
name (``services/inventory/primary_assets.merge_records``, written out below: a
migration never imports a rule later releases may change). A row saved before
#1134 that names its OpenCRQ asset only by ``opencrq_asset_id`` (no ``source``)
becomes a record of source ``opencrq`` with that id as ``external_id``; on a
typed row that key was a link only and is dropped. ``name_key`` is the key
``organization_primary_asset_links.primary_asset_key`` already holds, so every
link keeps resolving to its primary asset.

Idempotent: a primary asset's id is derived from its organization and name key
(uuid5), and every INSERT skips a row already there, so a re-run (a partial one
included) writes nothing twice. Bounded: one committed statement at a time, per
organization (rule 4); the CREATE TABLEs run under ``terminate_lock_holders``
and ``set_lock_timeout`` (rule 5).

From #5263 S2 the store (``services/inventory/primary_asset_store.py``) reads and writes these
tables alone; the ``inventory_entries`` rows of kind ``primary_asset`` are left as they were and no
longer read. Downgrade first writes each organization's primary assets back over those rows (one
row per primary asset, its merged fields and its lead record's provenance, in its order), then
drops the two tables, so a rollback keeps every write made since the upgrade.

Revision ID: p5263pasrc01
Revises: d5257kbcols01
Create Date: 2026-12-13 10:30:00.000000
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (DEFAULT_LOCK_TIMEOUT, set_lock_timeout,
                                    terminate_lock_holders)
from sqlalchemy.dialects import postgresql

revision: str = "p5263pasrc01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "d5257kbcols01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ASSETS = "inventory_primary_assets"
_RECORDS = "inventory_primary_asset_records"
_ENTRIES = "inventory_entries"

#: Written out (``services/organization/profile.HAND_SOURCES`` and ``AGENT_SOURCE_PREFIX`` at #5263).
_HAND_SOURCES = frozenset({"manual", "csv", "api"})
_MERGED_FIELDS = ("business_service", "owner", "criticality", "asset_names")
_CRITICALITIES = ("low", "medium", "high", "critical")


def _has_table(conn: sa.engine.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n"
            ),
            {"n": name},
        ).scalar()
    )


def _is_module(source: str) -> bool:
    return bool(source) and source not in _HAND_SOURCES and not source.startswith("agent:")


def _key(name: Any) -> str:
    return str(name or "").strip().casefold()[:200]


def record_of(row: dict[str, Any]) -> dict[str, Any] | None:
    """One ``inventory_entries`` primary-asset row as a record, or ``None`` when it has no name."""
    name = str(row.get("name") or "").strip()[:200]
    if not name:
        return None
    source = str(row.get("source") or "").strip().lower()
    external_id = str(row.get("external_id") or "").strip()[:200]
    legacy = str(row.get("opencrq_asset_id") or "").strip()[:200]
    if not source and legacy and not external_id:
        source, external_id = "opencrq", legacy
    source = source or "manual"
    return {
        "source": source,
        "external_id": external_id,
        "sync_id": str(row.get("sync_id") or "").strip()[:64],
        "name": name,
        "fields": {k: row[k] for k in _MERGED_FIELDS if k in row},
    }


def merge(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows of one organization merged into primary assets, each with its records (see the docstring)."""
    merged: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    by_address: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        record = record_of(row)
        if record is None:
            continue
        address = (record["source"], record["external_id"]) if record["external_id"] else None
        target = by_address.get(address) if address else None
        if target is None:
            target = by_key.get(_key(record["name"]))
        if target is None:
            target = {"name": record["name"], "records": []}
            merged.append(target)
        elif not _is_module(record["source"]) and all(_is_module(r["source"]) for r in target["records"]):
            target["name"] = record["name"]
        by_key.setdefault(_key(record["name"]), target)
        by_key.setdefault(_key(target["name"]), target)
        target["records"].append(record)
        if address:
            by_address[address] = target
    return merged


def merged_value(asset: dict[str, Any], name: str) -> Any:
    for record in sorted(asset["records"], key=lambda r: _is_module(r["source"])):
        value = record["fields"].get(name)
        if value not in (None, "", []):
            return value
    return "high" if name == "criticality" else ([] if name == "asset_names" else "")


#: The namespace of the derived primary asset ids (a constant: the ids must not change between runs).
_ID_NAMESPACE = uuid.UUID("6f1e3b52-5263-4c0a-9a57-7072696d6172")


def asset_id_of(org: Any, key: str) -> uuid.UUID:
    """The id the migration gives the primary asset *key* of organization *org* (stable across runs)."""
    return uuid.uuid5(_ID_NAMESPACE, f"{org}:{key}")


def _copy_organization(conn: sa.engine.Connection, org: Any) -> int:
    rows = [
        dict(data)
        for (data,) in conn.execute(
            sa.text(
                "SELECT data FROM inventory_entries WHERE organization_id = :org AND kind = 'primary_asset' ORDER BY position"
            ),
            {"org": org},
        ).all()
        if isinstance(data, dict)
    ]
    written = 0
    for position, asset in enumerate(merge(rows), start=1):
        asset_id = asset_id_of(org, _key(asset["name"]))
        criticality = str(merged_value(asset, "criticality") or "high").strip().lower()
        names = merged_value(asset, "asset_names")
        conn.execute(
            sa.text(
                "INSERT INTO inventory_primary_assets (id, organization_id, name, name_key, business_service, owner, criticality,"
                " asset_names, sources, position) VALUES (:id, :org, :name, :key, :service, :owner, :crit,"
                " CAST(:names AS jsonb), CAST(:sources AS jsonb), :position)"
                " ON CONFLICT (organization_id, name_key) DO NOTHING"
            ),
            {
                "id": asset_id,
                "org": org,
                "name": asset["name"],
                "key": _key(asset["name"]),
                "service": str(merged_value(asset, "business_service") or "")[:200],
                "owner": str(merged_value(asset, "owner") or "")[:200],
                "crit": criticality if criticality in _CRITICALITIES else "high",
                "names": json.dumps([str(n) for n in names] if isinstance(names, list) else []),
                "sources": json.dumps(list(dict.fromkeys(r["source"] for r in asset["records"]))),
                "position": position,
            },
        )
        seen: set[tuple[str, str]] = set()
        for record in asset["records"]:
            # Two typed rows of one name are one record of source manual (the first wins).
            address = (record["source"], record["external_id"])
            if address in seen:
                continue
            seen.add(address)
            conn.execute(
                sa.text(
                    "INSERT INTO inventory_primary_asset_records (id, organization_id, primary_asset_id, source, external_id, sync_id,"
                    " fields) VALUES (:id, :org, :asset, :source, :external, :sync, CAST(:fields AS jsonb))"
                    " ON CONFLICT (organization_id, primary_asset_id, source, external_id) DO NOTHING"
                ),
                {
                    "id": uuid.uuid4(),
                    "org": org,
                    "asset": asset_id,
                    "source": record["source"],
                    "external": record["external_id"],
                    "sync": record["sync_id"],
                    "fields": json.dumps({"name": record["name"], **record["fields"]}),
                },
            )
        written += 1
    return written


def copy_primary_assets(conn: sa.engine.Connection) -> int:
    """Each organization's primary-asset entries into the two tables (an autocommit connection); primary assets read."""
    if not _has_table(conn, _ENTRIES):
        return 0
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    written = 0
    try:
        orgs = conn.execute(
            sa.text("SELECT DISTINCT organization_id FROM inventory_entries WHERE kind = 'primary_asset' ORDER BY 1")
        ).all()
        for (org,) in orgs:
            written += _copy_organization(conn, org)
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    return written


def _org_column(table: str) -> sa.Column[Any]:
    return sa.Column(
        "organization_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("organizations.id", ondelete="CASCADE", name=f"fk_{table}_organization_id"),
        nullable=False,
    )


def _create_tables() -> None:
    op.create_table(
        _ASSETS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _org_column(_ASSETS),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("name_key", sa.String(200), nullable=False),
        sa.Column("business_service", sa.String(200), nullable=False, server_default=""),
        sa.Column("owner", sa.String(200), nullable=False, server_default=""),
        sa.Column("criticality", sa.String(20), nullable=False, server_default="high"),
        sa.Column("asset_names", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("sources", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("position", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("uq_inventory_primary_assets_name", _ASSETS, ["organization_id", "name_key"], unique=True)
    op.create_index("ix_inventory_primary_assets_position", _ASSETS, ["organization_id", "position"])
    op.create_table(
        _RECORDS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _org_column(_RECORDS),
        sa.Column(
            "primary_asset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                f"{_ASSETS}.id", ondelete="CASCADE", name="fk_inventory_primary_asset_records_primary_asset_id"
            ),
            nullable=False,
        ),
        sa.Column("source", sa.String(80), nullable=False, server_default="manual"),
        sa.Column("external_id", sa.String(200), nullable=False, server_default=""),
        sa.Column("sync_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("fields", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index(
        "uq_inventory_primary_asset_records_source",
        _RECORDS,
        ["organization_id", "primary_asset_id", "source", "external_id"],
        unique=True,
    )
    op.create_index(
        "ix_inventory_primary_asset_records_external", _RECORDS, ["organization_id", "source", "external_id"]
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _ASSETS):
        terminate_lock_holders(conn, "organizations")
        set_lock_timeout(conn)
        _create_tables()
    # Commits the CREATE TABLEs first: each organization's copy is its own short transaction.
    with op.get_context().autocommit_block():
        copy_primary_assets(op.get_bind())


def entry_of(asset: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """One primary asset (its columns) and its records as the ``inventory_entries`` row the release before reads."""
    lead = next((r for r in records if not _is_module(r["source"])), records[0] if records else None)
    row: dict[str, Any] = {
        "name": asset["name"],
        "business_service": asset["business_service"],
        "owner": asset["owner"],
        "criticality": asset["criticality"],
        "asset_names": list(asset["asset_names"] or []),
        "source": lead["source"] if lead else "manual",
        "external_id": lead["external_id"] if lead else "",
        "sync_id": lead["sync_id"] if lead else "",
    }
    if row["source"] == "opencrq" and row["external_id"]:
        row["opencrq_asset_id"] = row["external_id"][:100]
    return row


def _copy_back(conn: sa.engine.Connection) -> None:
    orgs = conn.execute(sa.text("SELECT DISTINCT organization_id FROM inventory_primary_assets ORDER BY 1")).all()
    for (org,) in orgs:
        assets = (
            conn.execute(
                sa.text(
                    "SELECT id, name, business_service, owner, criticality, asset_names FROM inventory_primary_assets"
                    " WHERE organization_id = :org ORDER BY position, name_key"
                ),
                {"org": org},
            )
            .mappings()
            .all()
        )
        records: dict[Any, list[dict[str, Any]]] = {}
        for r in conn.execute(
            sa.text(
                "SELECT primary_asset_id, source, external_id, sync_id FROM inventory_primary_asset_records"
                " WHERE organization_id = :org ORDER BY created_at, id"
            ),
            {"org": org},
        ).mappings():
            records.setdefault(r["primary_asset_id"], []).append(dict(r))
        conn.execute(
            sa.text("DELETE FROM inventory_entries WHERE organization_id = :org AND kind = 'primary_asset'"),
            {"org": org},
        )
        for position, asset in enumerate(assets, start=1):
            conn.execute(
                sa.text(
                    "INSERT INTO inventory_entries (id, organization_id, kind, position, name, data)"
                    " VALUES (:id, :org, 'primary_asset', :position, :name, CAST(:data AS jsonb))"
                ),
                {
                    "id": uuid.uuid4(),
                    "org": org,
                    "position": position,
                    "name": asset["name"][:200],
                    "data": json.dumps(entry_of(dict(asset), records.get(asset["id"], []))),
                },
            )


def downgrade() -> None:
    conn = op.get_bind()
    if _has_table(conn, _ASSETS) and _has_table(conn, _RECORDS) and _has_table(conn, _ENTRIES):
        _copy_back(conn)
    for table in (_RECORDS, _ASSETS):
        if _has_table(conn, table):
            terminate_lock_holders(conn, table)
            set_lock_timeout(conn)
            op.execute(f"DROP TABLE IF EXISTS {table}")
