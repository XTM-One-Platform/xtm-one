"""add the training plan columns to training_jobs

The Training planning board (``dev-docs/training.md`` > Planning board) plans
the jobs on the runners' GPUs and lets an agent deliver them: each job carries
its objective, priority, planned start, the lowest held-out verdict that
delivers it, when ``training_job.due`` was raised, and its delivery. Every
column is nullable, or carries a constant default (``priority``), as every
existing job: a draft without a planned start starts as soon as its runner is
free, as before.

Lock profile: nullable columns and a constant default are metadata-only, but
the ALTER still takes ACCESS EXCLUSIVE on ``training_jobs``, read by every job
page and runner report, so an open transaction that merely read it would queue
the ALTER behind itself in a rolling deploy. Canonical pre-flight: idempotency
probe -> terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Revision ID: z3906trplan01
Revises: z3879pqcloss01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "z3906trplan01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3879pqcloss01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "training_jobs"
_COLUMNS = {
    "objective": "TEXT",
    "priority": "VARCHAR(10) NOT NULL DEFAULT 'normal'",
    "planned_start_at": "TIMESTAMP WITH TIME ZONE",
    "acceptance_verdict": "VARCHAR(20)",
    "due_event_at": "TIMESTAMP WITH TIME ZONE",
    "delivered_at": "TIMESTAMP WITH TIME ZONE",
    "delivery_note": "TEXT",
}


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


def upgrade() -> None:
    conn = op.get_bind()
    missing = [name for name in _COLUMNS if not _column_exists(conn, _TABLE, name)]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in missing:
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {name} {_COLUMNS[name]}")


def downgrade() -> None:
    conn = op.get_bind()
    present = [name for name in _COLUMNS if _column_exists(conn, _TABLE, name)]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in present:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {name}")
