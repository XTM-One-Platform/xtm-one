"""move the former platform identifiers, the grc vertical and the event_type key

#5257 S4b (no legacy, Sam, 13 Dec 2026): the readers that translated a former
form at runtime are removed, so every stored one moves to its current form:

- ``platform_registrations.platform_identifier``, ``integrations.provider``,
  ``verticals.platform_identifier`` and
  ``platform_intent_declarations.platform_identifier``: ``openbas`` becomes
  ``openaev`` and ``opengrc`` becomes ``opencrq``. A row whose current form
  already exists on a UNIQUE column is the stale duplicate and is dropped.
- ``verticals.name``, ``intent_bindings.vertical`` and
  ``platform_registrations.business_vertical``: ``grc`` becomes ``crq``
  (``c1crq2vertical1`` did it once; this pass covers rows a later release
  wrote through the removed alias), and ``intents.name`` ``grc.<x>`` becomes
  ``crq.<x>`` unless that intent exists.
- ``assignments.trigger_config`` of an ``integration_event`` trigger: on a
  trigger marked exact (``event_matching: exact``), the only kind that read
  ``event_type`` and was polled through it, the key moves to ``event`` (an
  ``event`` already naming one wins). On any other trigger the key was never
  read: the row ran on every delivery of its provider and was never polled,
  so the key is dropped and ``event`` left as stored. Moving it there would
  make the poller pick the row up with no cursor and run the provider's
  latest page.

Idempotent: a second pass changes nothing. Downgrade is a no-op: every release
since the renames reads the current forms, and the former ones cannot be told
apart from the current ones once moved.

Revision ID: s5257nolegacy01
Revises: u5257dashviews01
Create Date: 2026-12-13 15:30:00.000000
"""
# ruff: noqa: S608 - only this module's own table and column names are interpolated.

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "s5257nolegacy01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5257dashviews01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FORMER_IDENTIFIERS: dict[str, str] = {"openbas": "openaev", "opengrc": "opencrq"}
FORMER_VERTICALS: dict[str, str] = {"grc": "crq"}
EVENT_MATCHING_KEY = "event_matching"
EVENT_MATCHING_EXACT = "exact"
_BATCH = 5000

#: (table, column, unique key columns besides the renamed one, or None when not unique)
_IDENTIFIER_COLUMNS: tuple[tuple[str, str, tuple[str, ...] | None], ...] = (
    ("platform_registrations", "platform_identifier", ()),
    ("integrations", "provider", None),
    ("verticals", "platform_identifier", None),
    ("platform_intent_declarations", "platform_identifier", ("intent_id",)),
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


def _rename_value(conn, table: str, column: str, unique_with: tuple[str, ...] | None, old: str, new: str) -> None:
    if column not in _columns(conn, table):
        return
    if unique_with is not None:
        same = "".join(f" AND d.{c} IS NOT DISTINCT FROM t.{c}" for c in unique_with)
        conn.execute(
            sa.text(
                f"DELETE FROM {table} t WHERE t.{column} = :old AND EXISTS ("
                f"SELECT 1 FROM {table} d WHERE d.{column} = :new{same})"
            ),
            {"old": old, "new": new},
        )
    conn.execute(sa.text(f"UPDATE {table} SET {column} = :new WHERE {column} = :old"), {"old": old, "new": new})


def move_event_type(config):
    """*config* without ``event_type`` (pure); anything else as is.

    Only a trigger marked exact read that key: there it moves to ``event``.
    Elsewhere it is dropped, ``event`` kept as stored, so a row that was never
    polled stays unpolled and its deliveries match as before.
    """
    if not isinstance(config, dict) or "event_type" not in config:
        return config
    moved = dict(config)
    former = moved.pop("event_type")
    if moved.get(EVENT_MATCHING_KEY) != EVENT_MATCHING_EXACT:
        return moved
    current = moved.get("event")
    if current is None or current == "" or (not _names_one(current) and _names_one(former)):
        moved["event"] = former
    return moved


def _names_one(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _move_event_type(conn) -> None:
    if not {"trigger_type", "trigger_config"} <= _columns(conn, "assignments"):
        return
    last = None
    while True:
        params: dict = {"limit": _BATCH}
        after = ""
        if last is not None:
            after = "AND CAST(id AS TEXT) > :last "
            params["last"] = last
        rows = conn.execute(
            sa.text(
                "SELECT id, CAST(trigger_config AS TEXT) AS config FROM assignments "
                "WHERE trigger_type = 'integration_event' "
                "AND CAST(trigger_config AS TEXT) LIKE '%\"event_type\"%' "
                f"{after}ORDER BY CAST(id AS TEXT) LIMIT :limit"
            ),
            params,
        ).fetchall()
        if not rows:
            return
        for row in rows:
            last = str(row.id)
            try:
                config = json.loads(row.config) if row.config else None
            except (TypeError, ValueError):
                continue
            moved = move_event_type(config)
            if moved is config:
                continue
            conn.execute(
                sa.text("UPDATE assignments SET trigger_config = CAST(:config AS JSON) WHERE id = :id"),
                {"id": row.id, "config": json.dumps(moved)},
            )
        if len(rows) < _BATCH:
            return


def _rename_binding_verticals(conn, old: str, new: str) -> None:
    """``intent_bindings.vertical`` *old* -> *new* under ``uq_intent_binding``.

    The key is ``(intent_id, vertical, user_id, agent_id)``: a binding already
    under *new* for the same intent, agent and user is dropped first, the
    pre-rename row wins, as ``c1crq2vertical1`` did.
    """
    if "vertical" not in _columns(conn, "intent_bindings"):
        return
    conn.execute(
        sa.text(
            "DELETE FROM intent_bindings dup WHERE dup.vertical = :new AND EXISTS ("
            "SELECT 1 FROM intent_bindings b WHERE b.vertical = :old "
            "AND b.intent_id = dup.intent_id AND b.agent_id IS NOT DISTINCT FROM dup.agent_id "
            "AND b.user_id IS NOT DISTINCT FROM dup.user_id)"
        ),
        {"old": old, "new": new},
    )
    conn.execute(
        sa.text("UPDATE intent_bindings SET vertical = :new WHERE vertical = :old"),
        {"old": old, "new": new},
    )


def _move_verticals(conn, old: str, new: str) -> None:
    _rename_value(conn, "verticals", "name", (), old, new)
    _rename_binding_verticals(conn, old, new)
    _rename_value(conn, "platform_registrations", "business_vertical", None, old, new)
    if "name" in _columns(conn, "intents"):
        conn.execute(
            sa.text(
                "UPDATE intents SET name = CAST(:new AS TEXT) || substr(name, length(CAST(:old AS TEXT)) + 1) "
                "WHERE name LIKE CAST(:prefix AS TEXT) AND NOT EXISTS ("
                "SELECT 1 FROM intents i WHERE i.name = CAST(:new AS TEXT) "
                "|| substr(intents.name, length(CAST(:old AS TEXT)) + 1))"
            ),
            {"old": f"{old}.", "new": f"{new}.", "prefix": f"{old}.%"},
        )


def upgrade() -> None:
    conn = op.get_bind()
    set_lock_timeout(conn)
    for table, column, unique_with in _IDENTIFIER_COLUMNS:
        for old, new in FORMER_IDENTIFIERS.items():
            _rename_value(conn, table, column, unique_with, old, new)
    for old, new in FORMER_VERTICALS.items():
        _move_verticals(conn, old, new)
    _move_event_type(conn)


def downgrade() -> None:
    """No-op: every release since the renames reads the current forms."""
