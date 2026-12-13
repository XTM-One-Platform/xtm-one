"""drop the retired organization_context built-in group id from stored selections

#5251 S7d (no alias, Sam): the profile write group retired by #5222 was still
read as ``inventory`` through ``RENAMED_BUILTIN_GROUPS``. That alias is gone, so
any stored selection still naming it is rewritten here (``t5222tiles01`` did it
once; this pass covers a row written by a release that still accepted the id):

- ``builtin_tool_ids``: ``organization_context`` becomes ``inventory``, order
  kept, no id twice.
- ``builtin_allowed_tools``: the ``organization_context`` list is dropped; the
  inventory functions it named join a scoped ``inventory`` list (an unscoped
  ``inventory`` stays unscoped), so nothing is gained or lost.

Idempotent: a second pass changes nothing. Downgrade is a no-op.

Revision ID: u5251orggrp01
Revises: r5251toolnames01
Create Date: 2026-12-13 10:25:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "u5251orggrp01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r5251toolnames01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RETIRED = "organization_context"
_INVENTORY = "inventory"
#: Written out: a migration never imports a list that later releases may change.
INVENTORY_WRITES: frozenset[str] = frozenset(
    {
        "upsert_inventory_rows",
        "remove_inventory_rows",
        "run_inventory_import",
        "list_inventory_syncs",
        "create_inventory_sync",
        "update_inventory_sync",
        "run_inventory_sync",
    }
)


def migrate_selection(ids, allowed):
    """*ids* and *allowed* without the retired id (pure); anything not a list / dict as is."""
    new_ids = ids
    if isinstance(ids, list) and _RETIRED in ids:
        new_ids = list(dict.fromkeys(_INVENTORY if name == _RETIRED else name for name in ids))
    new_allowed = allowed
    if isinstance(allowed, dict) and _RETIRED in allowed:
        new_allowed = {k: v for k, v in allowed.items() if k != _RETIRED}
        retired = allowed.get(_RETIRED)
        if isinstance(new_allowed.get(_INVENTORY), list) and isinstance(retired, list):
            extra = [fn for fn in retired if fn in INVENTORY_WRITES and fn not in new_allowed[_INVENTORY]]
            new_allowed[_INVENTORY] = [*new_allowed[_INVENTORY], *extra]
        new_allowed = new_allowed or None
    return new_ids, new_allowed


def _load(value, kind):
    if value is None or isinstance(value, kind):
        return value
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return None
    return loaded if isinstance(loaded, kind) else None


def _columns(conn, table: str) -> set[str]:
    rows = conn.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table"
        ),
        {"table": table},
    )
    return {row[0] for row in rows}


def upgrade() -> None:
    conn = op.get_bind()
    for table in ("agents", "assignments"):
        if not {"builtin_tool_ids", "builtin_allowed_tools"} <= _columns(conn, table):
            continue
        rows = conn.execute(
            sa.text(
                f"SELECT id, builtin_tool_ids AS ids, builtin_allowed_tools AS allowed FROM {table} "  # noqa: S608 - fixed names
                "WHERE CAST(builtin_tool_ids AS TEXT) LIKE '%organization_context%' "
                "OR CAST(builtin_allowed_tools AS TEXT) LIKE '%organization_context%'"
            )
        ).fetchall()
        for row in rows:
            ids, allowed = _load(row.ids, list), _load(row.allowed, dict)
            new_ids, new_allowed = migrate_selection(ids, allowed)
            if new_ids == ids and new_allowed == allowed:
                continue
            conn.execute(
                sa.text(
                    f"UPDATE {table} SET builtin_tool_ids = CAST(:ids AS JSON), "  # noqa: S608 - fixed names
                    "builtin_allowed_tools = CAST(:allowed AS JSON) WHERE id = :id"
                ),
                {
                    "id": row.id,
                    "ids": json.dumps(new_ids) if new_ids is not None else None,
                    "allowed": json.dumps(new_allowed) if new_allowed else None,
                },
            )


def downgrade() -> None:
    """No-op: ``inventory`` is the id every release since #5222 answers."""
