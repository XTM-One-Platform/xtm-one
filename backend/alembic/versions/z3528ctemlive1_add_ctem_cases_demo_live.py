"""add ctem_cases.demo_live

A demo copy reset to a gate (#3517) whose card is answered runs its own steps as
in production from then on (#3528): case runs and events, the OpenCTI and OpenAEV
objects and the validation results, keyed by the copy alone. ``demo_live`` marks
it. FALSE for every existing case.

Lock profile: ``ADD COLUMN ... NOT NULL DEFAULT false`` is metadata-only on
PostgreSQL 11+ (a constant default is not written into existing rows), but the
ALTER still takes ACCESS EXCLUSIVE on ``ctem_cases``, read by every case view
and loop pass, so an open transaction that merely read it queues the ALTER
behind itself in a rolling deploy. Canonical pre-flight: idempotency probe ->
terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Revision ID: z3528ctemlive1
Revises: y3475ctemdemo1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "z3528ctemlive1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "y3475ctemdemo1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_cases"
_COLUMN = "demo_live"


def _column_exists(conn: sa.engine.Connection, table: str, column: str) -> bool:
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
    if _column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} BOOLEAN NOT NULL DEFAULT false")


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
