"""add a2a_exposures.run_as_chosen_at and run_as_chosen_by_user_id, an administrator's choice of identity (#7507)

NULL on every exposure that already exists: its identity stands as it is, and
nothing about it changes until an administrator chooses one.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - each column is added only when missing.
* Lock-safe - nullable columns with no default, no table rewrite, on a table of one row per exposed agent.
* Reversible - the downgrade drops the columns; the identity in force stays in ``run_as_user_id``.

Revision ID: a7507runas1
Revises: c7490carrierq1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "a7507runas1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "c7490carrierq1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE, _AT, _BY = "a2a_exposures", "run_as_chosen_at", "run_as_chosen_by_user_id"


def _columns() -> set[str] | None:
    """The columns of the table, None when there is no table."""
    tables = sa.inspect(op.get_bind())
    return {column["name"] for column in tables.get_columns(_TABLE)} if tables.has_table(_TABLE) else None


def upgrade() -> None:
    columns = _columns()
    if columns is None or {_AT, _BY} <= columns:
        return
    conn = op.get_bind()
    # The foreign key takes a lock on ``users`` too.
    for table in ("users", _TABLE):
        terminate_lock_holders(conn, table)
    set_lock_timeout(conn)
    if _AT not in columns:
        op.add_column(_TABLE, sa.Column(_AT, sa.DateTime(timezone=True), nullable=True))
    if _BY not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                _BY,
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )


def downgrade() -> None:
    present = [column for column in (_BY, _AT) if column in (_columns() or ())]
    if not present:
        return
    conn = op.get_bind()
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for column in present:
        op.drop_column(_TABLE, column)
