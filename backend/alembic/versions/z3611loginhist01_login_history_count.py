"""platform_settings.login_history_count: sign-ins shown in a person's login history

One integer column on the settings singleton, 5 by default, 0 hides the history
(``services/login_history.py``).

Lock safety: ``ADD COLUMN ... NOT NULL DEFAULT <constant>`` is catalogue-only on
PostgreSQL 11+ (no table rewrite), on a single-row table; guarded by an
idempotency probe and ``set_lock_timeout``. Reversible: ``downgrade`` drops it.

Revision ID: z3611loginhist01
Revises: x3286launch01
Create Date: 2026-12-04 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "z3611loginhist01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "x3286launch01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "platform_settings"
_COLUMN = "login_history_count"


def _column_exists(conn, table: str, column: str) -> bool:
    inspector = sa.inspect(conn)
    if not inspector.has_table(table):
        return False
    return any(col["name"] == column for col in inspector.get_columns(table))


def upgrade() -> None:
    conn = op.get_bind()
    # Guarded: the migrations CI job runs upgrade twice.
    if _column_exists(conn, _TABLE, _COLUMN):
        return
    set_lock_timeout(conn)
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.Integer(), nullable=False, server_default="5"))


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn, _TABLE, _COLUMN):
        return
    set_lock_timeout(conn)
    op.drop_column(_TABLE, _COLUMN)
