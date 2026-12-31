"""add cost_carriers.carries_quota, the option to move the quota of the runs nobody starts (#7490)

Off for every carrier that already exists: they carry the cost alone.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - the column is added only when missing.
* Lock-safe - a constant default, no table rewrite, on a table of one row per decision of an administrator.
* Reversible - the downgrade drops the column.

Revision ID: c7490carrierq1
Revises: a7459removal1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "c7490carrierq1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "a7459removal1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE, _COLUMN = "cost_carriers", "carries_quota"


def _columns() -> set[str] | None:
    """The columns of the table, None when there is no table."""
    tables = sa.inspect(op.get_bind())
    return {column["name"] for column in tables.get_columns(_TABLE)} if tables.has_table(_TABLE) else None


def upgrade() -> None:
    columns = _columns()
    if columns is None or _COLUMN in columns:
        return
    conn = op.get_bind()
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    if _COLUMN not in (_columns() or ()):
        return
    conn = op.get_bind()
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.drop_column(_TABLE, _COLUMN)
