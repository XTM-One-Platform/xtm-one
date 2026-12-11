"""add platform_builds.rollout_completed_at: a follow-up release event once a mixed rollout completes (#4701)

``platform_builds.rollout_completed_at`` is when no older build, worker
included, was seen beside the released build any more. A build released past
the settle limit while older builds were still seen (``rollout_complete:
false``) gets it later, from the process that sees the drain end and publishes
the follow-up ``platform.release.deployed`` with ``rollout_complete: true``.
Every row already released is stamped with its ``released_at``, so no past
build raises a follow-up.

A nullable column with no default: metadata-only on PG 11+, no rewrite. It
follows the lock-safe recipe (idempotency probe, ``terminate_lock_holders``,
``set_lock_timeout``, guarded DDL) both ways.

Revision ID: t4701rollcmp1
Revises: t4714ucredkey1
Create Date: 2026-12-10 17:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "t4701rollcmp1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "t4714ucredkey1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "platform_builds"
_COLUMN = "rollout_completed_at"


def _column_exists(conn: sa.engine.Connection) -> bool:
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
    if not _column_exists(conn):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} TIMESTAMP WITH TIME ZONE")
    # The builds released before this column never raise a follow-up.
    op.execute(
        "UPDATE platform_builds SET rollout_completed_at = released_at "
        "WHERE rollout_completed_at IS NULL AND released_at IS NOT NULL"
    )


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
