"""move the former product ids of the CTEM and inventory stores to the current ones

#5257 S6 (no legacy, Sam, 13 Dec 2026): ``s5257nolegacy01`` moved the
registrations, integrations, verticals and intent declarations; the readers
that still accepted ``openbas`` (OpenAEV) and ``opengrc`` (OpenCRQ) in the CTEM
and inventory stores are removed, so every stored value moves first:

- the source columns: ``ctem_signals.source_provider``,
  ``ctem_surface_observations.source_provider``,
  ``exposure_findings.source_provider``, ``organization_context_syncs.source``,
  ``organization_asset_records.source``, ``organization_asset_groups.source``,
  ``organization_asset_sources.source``, ``ctem_case_issues.source`` and
  ``ctem_crypto_inventories.source``. A row whose current form already exists
  under the same UNIQUE key is the stale duplicate and is dropped (the current
  one was written by the renamed product and is the fresher).
- ``ctem_cases.validations``: the ``provider`` of each entry.

Idempotent: a second pass changes nothing. Downgrade is a no-op: the moved
values cannot be told apart from the ones written under the current ids, and
every release since the renames reads the current ids.

Revision ID: f5257prodids01
Revises: w5395orphsync01
Create Date: 2026-12-14 12:00:00.000000
"""
# ruff: noqa: S608 - only this module's own table and column names are interpolated.

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "f5257prodids01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "w5395orphsync01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FORMER_IDS: dict[str, str] = {"openbas": "openaev", "opengrc": "opencrq"}
_BATCH = 2000

#: (table, column, the other columns of its UNIQUE key, or None when not unique)
SOURCE_COLUMNS: tuple[tuple[str, str, tuple[str, ...] | None], ...] = (
    ("ctem_signals", "source_provider", None),
    ("ctem_surface_observations", "source_provider", None),
    ("exposure_findings", "source_provider", ("organization_id", "integration_id", "asset_key", "finding_key")),
    ("organization_context_syncs", "source", None),
    ("organization_asset_records", "source", ("organization_id", "external_id")),
    ("organization_asset_groups", "source", ("organization_id", "external_id")),
    ("organization_asset_sources", "source", ("organization_id", "external_id")),
    ("ctem_case_issues", "source", ("case_id", "external_id")),
    ("ctem_crypto_inventories", "source", ("organization_id", "asset_ref")),
)


def _columns(conn, table: str) -> set[str]:
    rows = conn.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table"
        ),
        {"table": table},
    )
    return {row[0] for row in rows}


def _in_batches(conn: sa.engine.Connection, statement: str, params: dict[str, str]) -> None:
    """Run *statement* (bounded by ``LIMIT :limit``) until it touches fewer than ``_BATCH`` rows.

    Each pass removes its rows from the next pass's filter (deleted, or moved off
    ``:old``), so the loop ends; one statement never holds more than ``_BATCH``
    row locks (backend/AGENTS.md, migration rule 4: no unbounded backfill).
    """
    while True:
        result = conn.execute(sa.text(statement), {**params, "limit": _BATCH})
        if result.rowcount is None or result.rowcount < _BATCH:
            return


def move_column_statements(
    table: str, column: str, unique_with: tuple[str, ...] | None, key: str = "id"
) -> tuple[str | None, str]:
    """The batched duplicate DELETE (``None`` when the column is not unique) and the batched UPDATE (pure)."""
    delete = None
    if unique_with is not None:
        same = "".join(f" AND d.{c} IS NOT DISTINCT FROM t.{c}" for c in unique_with)
        delete = (
            f"DELETE FROM {table} WHERE {key} IN ("
            f"SELECT t.{key} FROM {table} t WHERE t.{column} = :old AND EXISTS ("
            f"SELECT 1 FROM {table} d WHERE d.{column} = :new{same}) LIMIT :limit)"
        )
    update = (
        f"UPDATE {table} SET {column} = :new WHERE {key} IN ("
        f"SELECT {key} FROM {table} WHERE {column} = :old LIMIT :limit)"
    )
    return delete, update


def _move_column(conn, table: str, column: str, unique_with: tuple[str, ...] | None, old: str, new: str) -> None:
    present = _columns(conn, table)
    if column not in present:
        return
    # ``ctid`` (PostgreSQL row address) bounds a table without an ``id`` column.
    key = "id" if "id" in present else "ctid"
    unique = unique_with if unique_with is not None and set(unique_with) <= present else None
    delete, update = move_column_statements(table, column, unique, key)
    params = {"old": old, "new": new}
    if delete is not None:
        _in_batches(conn, delete, params)
    _in_batches(conn, update, params)


def moved_validations(entries):
    """*entries* with each former ``provider`` moved to its current id, or ``None`` when nothing moves (pure)."""
    if not isinstance(entries, list):
        return None
    changed = False
    out = []
    for entry in entries:
        if isinstance(entry, dict):
            provider = entry.get("provider")
            current = FORMER_IDS.get(provider.strip().lower()) if isinstance(provider, str) else None
            if current is not None:
                entry = {**entry, "provider": current}
                changed = True
        out.append(entry)
    return out if changed else None


def _move_validations(conn) -> None:
    if "validations" not in _columns(conn, "ctem_cases"):
        return
    like = " OR ".join(f"lower(CAST(validations AS TEXT)) LIKE '%{old}%'" for old in FORMER_IDS)
    last = None
    while True:
        params: dict = {"limit": _BATCH}
        after = ""
        if last is not None:
            after = "AND CAST(id AS TEXT) > :last "
            params["last"] = last
        rows = conn.execute(
            sa.text(
                "SELECT id, CAST(validations AS TEXT) AS entries FROM ctem_cases "
                f"WHERE ({like}) {after}ORDER BY CAST(id AS TEXT) LIMIT :limit"
            ),
            params,
        ).fetchall()
        if not rows:
            return
        for row in rows:
            last = str(row.id)
            try:
                entries = json.loads(row.entries) if row.entries else None
            except (TypeError, ValueError):
                continue
            moved = moved_validations(entries)
            if moved is None:
                continue
            conn.execute(
                sa.text("UPDATE ctem_cases SET validations = CAST(:entries AS JSON) WHERE id = :id"),
                {"id": row.id, "entries": json.dumps(moved)},
            )
        if len(rows) < _BATCH:
            return


def upgrade() -> None:
    conn = op.get_bind()
    set_lock_timeout(conn)
    for table, column, unique_with in SOURCE_COLUMNS:
        for old, new in FORMER_IDS.items():
            _move_column(conn, table, column, unique_with, old, new)
    _move_validations(conn)


def downgrade() -> None:
    """No-op: the moved values cannot be told apart from the current ones."""
