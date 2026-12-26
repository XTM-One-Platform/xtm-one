"""add users.main_department_id, the department an administrator set on a person

It decides before the directory and the group rules (issue #6669). NULL: the
chain decides, as before.

Lock profile: one nullable column with no default on ``users``, metadata only.

Revision ID: c6669maindept1
Revises: c6669carrier1
Create Date: 2026-12-26 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "c6669maindept1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "c6669carrier1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("users")
    return any(column["name"] == "main_department_id" for column in columns)


def upgrade() -> None:
    if _has_column():
        return
    conn = op.get_bind()
    terminate_lock_holders(conn, "users")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS main_department_id UUID")


def downgrade() -> None:
    if not _has_column():
        return
    conn = op.get_bind()
    terminate_lock_holders(conn, "users")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS main_department_id")
