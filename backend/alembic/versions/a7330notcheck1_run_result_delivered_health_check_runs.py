"""assignment_runs.result_delivered and health_check_runs: what was not finished, what was not checked

``assignment_runs.result_delivered`` (#7330): a tool stored the run's whole
result, so a limit that stops the run afterwards leaves it complete
(``app/services/run_outcome.py``). ``health_check_runs``: what the last run of
each deterministic Platform Health check did, so a module's score is shown with
the checks behind it (``app/services/health/engine.py``).

The column is NOT NULL with a constant default: metadata-only, but the ALTER
takes ACCESS EXCLUSIVE on a table every run reads. Canonical pre-flight:
idempotency probe -> terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Revision ID: a7330notcheck1
Revises: z3275runstate1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "a7330notcheck1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3275runstate1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RUNS = "assignment_runs"
_COLUMN = "result_delivered"
_CHECK_RUNS = "health_check_runs"
_MODULES = "('agents', 'fleets', 'xtm_one', 'opencti', 'openaev', 'opencrq')"
_STATES = "('read', 'not_read', 'failed', 'no_subject')"


def _column_exists(conn: sa.Connection) -> bool:
    # Scoped to the active schema: information_schema.columns spans every
    # schema, and a same-named table elsewhere must not skip the ADD COLUMN.
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :table AND column_name = :column"
            ),
            {"table": _RUNS, "column": _COLUMN},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_CHECK_RUNS):
        op.create_table(
            _CHECK_RUNS,
            sa.Column("check_id", sa.String(96), primary_key=True),
            sa.Column("module", sa.String(16), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("ran_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.CheckConstraint(f"module IN {_MODULES}", name="ck_health_check_runs_module_valid"),
            sa.CheckConstraint(f"state IN {_STATES}", name="ck_health_check_runs_state_valid"),
        )
    if _column_exists(conn):
        return
    terminate_lock_holders(conn, _RUNS)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_RUNS} ADD COLUMN IF NOT EXISTS {_COLUMN} BOOLEAN NOT NULL DEFAULT false")


def downgrade() -> None:
    conn = op.get_bind()
    if sa.inspect(conn).has_table(_CHECK_RUNS):
        op.drop_table(_CHECK_RUNS)
    if not _column_exists(conn):
        return
    terminate_lock_holders(conn, _RUNS)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_RUNS} DROP COLUMN IF EXISTS {_COLUMN}")
