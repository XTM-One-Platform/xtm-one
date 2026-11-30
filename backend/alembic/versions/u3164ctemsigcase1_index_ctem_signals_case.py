"""ctem_signals: index the signals of a case (#3164)

``ctem_signals.observed_by_case`` (the loop measures), the case detail and the
case list read the signals of cases by ``case_id IN (...)``; with no index the
read scanned the table, seconds on a deployment of 7,000 signals. Partial on
``case_id IS NOT NULL``: most signals open no case.

Built in place inside an autocommit block (``create_index_in_place``, a
performance index: a failure is logged and ``_ensure_model_indexes`` builds the
model-declared index after the upgrade).

Revision ID: u3164ctemsigcase1
Revises: t3020mediafb1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "u3164ctemsigcase1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "t3020mediafb1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_INDEX = "ix_ctem_signals_case"


def _has_table(conn: sa.engine.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": _TABLE},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, _TABLE, "(case_id) WHERE case_id IS NOT NULL")


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
