"""add ctem_cases.risk_expected_loss and risk_currency

The expected loss OpenCRQ returned for a post-quantum case once its owner confirmed
the data context (#3879), so the case list orders migrate cryptography cases by
it without reading every case's events. NULL, the value of every existing case,
means not priced: the list keeps its order for those.

Lock profile: two ``ADD COLUMN`` with no default are metadata-only, but the ALTER
still takes ACCESS EXCLUSIVE on ``ctem_cases``, read by every list, so an open
transaction that merely read it queues the ALTER behind itself in a rolling
deploy. Canonical pre-flight: idempotency probe -> terminate_lock_holders ->
set_lock_timeout -> guarded DDL.

Revision ID: z3879pqcloss01
Revises: z3877presence1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "z3879pqcloss01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3877presence1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_cases"
_COLUMNS = (("risk_expected_loss", "DOUBLE PRECISION"), ("risk_currency", "VARCHAR(3)"))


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
    missing = [(name, kind) for name, kind in _COLUMNS if not _column_exists(conn, _TABLE, name)]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    adds = ", ".join(f"ADD COLUMN IF NOT EXISTS {name} {kind}" for name, kind in missing)
    op.execute(f"ALTER TABLE {_TABLE} {adds}")


def downgrade() -> None:
    conn = op.get_bind()
    present = [name for name, _ in _COLUMNS if _column_exists(conn, _TABLE, name)]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    drops = ", ".join(f"DROP COLUMN IF EXISTS {name}" for name in present)
    op.execute(f"ALTER TABLE {_TABLE} {drops}")
