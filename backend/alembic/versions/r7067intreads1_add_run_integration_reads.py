"""add assignment_runs.integration_reads (#7067)

Each integration a run called and how many of its calls succeeded, so a stage
assessment that says a product returned data can be checked against the calls
made. NULL means unknown: a run stored before the column stays as it is.
Nullable JSON, no default, no backfill: catalogue-only.

Revision ID: r7067intreads1
Revises: w7063blockat1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "r7067intreads1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "w7063blockat1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table("assignment_runs"):
        return
    if "integration_reads" in {c["name"] for c in inspector.get_columns("assignment_runs")}:
        return
    terminate_lock_holders(conn, "assignment_runs")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE assignment_runs ADD COLUMN IF NOT EXISTS integration_reads JSON")


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table("assignment_runs"):
        return
    if "integration_reads" not in {c["name"] for c in inspector.get_columns("assignment_runs")}:
        return
    terminate_lock_holders(conn, "assignment_runs")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE assignment_runs DROP COLUMN IF EXISTS integration_reads")
