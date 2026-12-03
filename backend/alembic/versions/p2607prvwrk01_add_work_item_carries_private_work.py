"""add work_items.carries_private_work

``carries_private_work`` is set by the platform, never by an agent, when the
item is filed or updated from work that reads a person's private agent
memory (a conversation, a run or a flow run in a person's lane), and never
cleared: the inbox run, CI re-trigger and flow run the item starts then keep
a person's lane. A boolean with a constant default: ``ADD COLUMN`` is
metadata-only. The backfill marks the items filed from a conversation, the
origin the column can read without the run it names.

Revision ID: p2607prvwrk01
Revises: z3528ctemlive1
Create Date: 2026-12-03 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "p2607prvwrk01"
# NOT a constant: must always be the base branch's CURRENT head, re-pointed
# whenever it gains a migration (backend/AGENTS.md > "Database migrations
# (safety)", rule 1).
down_revision: str | Sequence[str] | None = "z3528ctemlive1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "work_items"
_COLUMN = "carries_private_work"


def _column_exists(conn) -> bool:
    # Scoped to the active schema: information_schema spans every schema.
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :table AND column_name = :column"
            ),
            {"table": _TABLE, "column": _COLUMN},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _column_exists(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} BOOLEAN NOT NULL DEFAULT false")
    op.execute("UPDATE work_items SET carries_private_work = true WHERE conversation_id IS NOT NULL")


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
