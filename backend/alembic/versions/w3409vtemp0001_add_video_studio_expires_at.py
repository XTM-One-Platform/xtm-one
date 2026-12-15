"""add expires_at to video_projects, video_takes and video_clips

A throwaway video, recording or AI shot (``temporary`` on ``create_video``,
``record_browser_demo``, ``generate_video_clip``) stores when the temporary
sweep (``services/video_studio/temporary.py``) deletes it (#3409). NULL for
every existing row: nothing is ever made temporary after the fact.

Lock profile: a nullable column with no default is metadata-only, but the ALTER
takes ACCESS EXCLUSIVE on each table, read by every Studio page and by the
workers, so each one follows the canonical pre-flight: idempotency probe ->
terminate_lock_holders -> set_lock_timeout -> guarded DDL. The partial indexes
on ``expires_at IS NOT NULL`` cover only the throwaways (none at upgrade), built
in place in an autocommit block.

Revision ID: w3409vtemp0001
Revises: w3343wmcp0001
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (create_index_in_place, set_lock_timeout,
                                    terminate_lock_holders)

# revision identifiers, used by Alembic.
revision: str = "w3409vtemp0001"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "w3343wmcp0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("video_projects", "video_takes", "video_clips")
_COLUMN = "expires_at"


def _column_exists(conn, table: str, column: str) -> bool:
    # Scoped to the active schema: information_schema.columns spans every
    # schema, and a same-named table elsewhere must not skip the ADD COLUMN.
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :table AND column_name = :column"
            ),
            {"table": table, "column": column},
        ).scalar()
    )


def _index(table: str) -> str:
    return f"ix_{table}_expires_at"


def upgrade() -> None:
    conn = op.get_bind()
    for table in _TABLES:
        if _column_exists(conn, table, _COLUMN):
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {_COLUMN} TIMESTAMP WITH TIME ZONE")
    with op.get_context().autocommit_block():
        for table in _TABLES:
            create_index_in_place(op.get_bind(), _index(table), table, f"({_COLUMN}) WHERE {_COLUMN} IS NOT NULL")


def downgrade() -> None:
    conn = op.get_bind()
    for table in _TABLES:
        if not _column_exists(conn, table, _COLUMN):
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        op.execute(f"DROP INDEX IF EXISTS {_index(table)}")
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {_COLUMN}")
