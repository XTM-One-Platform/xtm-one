"""add file_attachments.stored_by_agent_id (#7088)

The agent that stored a file with one of its tools, so the agent can delete it
when the row has neither a conversation nor a run (a turn of an agent account).
NULL means no agent is known: a person's file, or a row stored before the
column, never guessed.

Lock profile: a nullable column without a default is a catalog change, and
PostgreSQL does not scan the table for a foreign key added with such a column.
It locks ``file_attachments`` and ``agents`` for that instant, under
``terminate_lock_holders`` and ``set_lock_timeout``. The index is built with
``create_index_in_place`` in an autocommit block: reads go on while it builds.

Revision ID: s7088storedby1
Revises: r7067intreads1
Create Date: 2026-12-28 13:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import column_exists, create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "s7088storedby1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r7067intreads1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "file_attachments"
_COLUMN = "stored_by_agent_id"
_INDEX = "ix_file_attachments_stored_by_agent_id"


def _lock_belt(conn) -> None:
    """The foreign key's DDL locks both tables."""
    terminate_lock_holders(conn, _TABLE)
    terminate_lock_holders(conn, "agents")
    set_lock_timeout(conn)


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE) or not inspector.has_table("agents"):
        return
    if not column_exists(conn, _TABLE, _COLUMN):
        _lock_belt(conn)
        op.execute(
            f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} UUID REFERENCES agents(id) ON DELETE SET NULL"
        )
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, _TABLE, f"({_COLUMN})")


def downgrade() -> None:
    conn = op.get_bind()
    if not column_exists(conn, _TABLE, _COLUMN):
        return
    _lock_belt(conn)
    # The index and the foreign key go with the column.
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
