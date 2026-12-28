"""What each inbound webhook call reached, and the address it used

Adds ``method``, ``url``, ``reached`` and ``reached_keys`` to ``webhook_calls``,
and ``reached`` to ``webhook_call_counts``. The columns mirror
``app/models/webhook_call.py``. Nothing is written into the rows already there:
the calls recorded before read as "not recorded" for these facts.

**Lock safety.** Nullable columns or constant defaults: no rewrite. The index
is built in place, outside the migration's transaction.

Revision ID: w7214reached1
Revises: w7136whcalls1
Create Date: 2026-12-28 22:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "w7214reached1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "w7136whcalls1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_webhook_calls_reached_keys"
_COLUMNS = {
    "webhook_calls": {
        "method": "TEXT NOT NULL DEFAULT ''",
        "url": "TEXT NOT NULL DEFAULT ''",
        "reached": "JSONB",
        "reached_keys": "TEXT[] NOT NULL DEFAULT '{}'",
    },
    "webhook_call_counts": {"reached": "JSONB"},
}


def _present(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    conn = op.get_bind()
    for table, columns in _COLUMNS.items():
        missing = {name: definition for name, definition in columns.items() if name not in _present(table)}
        if not missing:
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        for name, definition in missing.items():
            op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {definition}")
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, "webhook_calls", "USING gin (reached_keys)")


def downgrade() -> None:
    conn = op.get_bind()
    for table, columns in _COLUMNS.items():
        present = [name for name in columns if name in _present(table)]
        if not present:
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        for name in present:
            # Dropping ``reached_keys`` drops its index.
            op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {name}")
