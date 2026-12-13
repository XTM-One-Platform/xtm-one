"""drop the former organization tool names from stored allow and deny lists

#5251 S7 (no deprecated name, Sam): the #5188 former names of the organization
and inventory agent tools (``get_organization_context``, ``update_organization_context``,
``upsert_organization_rows`` ...) are no longer answered. Every stored
``builtin_allowed_tools`` list (agents, assignments) and ``tool_deny_list``
(agents) naming one is rewritten under the current name, order kept, no name
twice, so no agent or assignment loses or gains a function.

Idempotent: a second pass changes nothing. Downgrade is a no-op: the current
names are the ones every release since #5188 answers.

Revision ID: r5251toolnames01
Revises: s5251domset01
Create Date: 2026-12-13 09:10:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "r5251toolnames01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5251domset01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Written out: a migration never imports a list that later releases may change.
FORMER_NAMES: dict[str, str] = {
    "get_organization_context": "get_organization",
    "update_organization_context": "update_organization",
    "upsert_organization_rows": "upsert_inventory_rows",
    "remove_organization_rows": "remove_inventory_rows",
    "run_organization_import": "run_inventory_import",
    "list_organization_syncs": "list_inventory_syncs",
    "create_organization_sync": "create_inventory_sync",
    "update_organization_sync": "update_inventory_sync",
    "run_organization_sync": "run_inventory_sync",
}


def renamed(names):
    """*names* (a list) under the current names, order kept, no name twice; anything else as is."""
    if not isinstance(names, list):
        return names
    return list(dict.fromkeys(FORMER_NAMES.get(n, n) if isinstance(n, str) else n for n in names))


def renamed_map(allowed):
    """Each list of *allowed* (a group -> names map) renamed; anything else as is."""
    if not isinstance(allowed, dict):
        return allowed
    return {group: renamed(names) for group, names in allowed.items()}


def _load(value):
    if value is None or isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _columns(conn, table: str) -> set[str]:
    rows = conn.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table"
        ),
        {"table": table},
    )
    return {row[0] for row in rows}


def _rewrite(conn, table: str, column: str, rename) -> None:
    rows = conn.execute(
        sa.text(f"SELECT id, {column} AS value FROM {table} WHERE {column} IS NOT NULL")  # noqa: S608 - fixed names
    ).fetchall()
    for row in rows:
        value = _load(row.value)
        new = rename(value)
        if new == value:
            continue
        conn.execute(
            sa.text(f"UPDATE {table} SET {column} = CAST(:value AS JSON) WHERE id = :id"),  # noqa: S608 - fixed names
            {"id": row.id, "value": json.dumps(new)},
        )


def upgrade() -> None:
    conn = op.get_bind()
    for table in ("agents", "assignments"):
        columns = _columns(conn, table)
        if "builtin_allowed_tools" in columns:
            _rewrite(conn, table, "builtin_allowed_tools", renamed_map)
        if "tool_deny_list" in columns:
            _rewrite(conn, table, "tool_deny_list", renamed)


def downgrade() -> None:
    """No-op: the current names are answered by every release since #5188."""
