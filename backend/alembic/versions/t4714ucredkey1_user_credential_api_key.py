"""Add integration_user_credentials.api_key_enc: a person's own API key (#4714).

A ``per_user`` integration connected with an API key lets each person it is
shared with enter their own key; the key is stored on that person's credential
row, Fernet-encrypted (invariant 2), never on the integration. One nullable
column, no row written, no default: nothing reads it before a person saves a
key, so no run changes credential with this revision.

Idempotent: the column is added only when absent, under ``set_lock_timeout``
(dev-docs/reference/migrations-safety.md); no ``terminate_lock_holders``.

Revision ID: t4714ucredkey1
Revises: s4686addsrc1
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "t4714ucredkey1"
down_revision: str | None = "s4686addsrc1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "integration_user_credentials"
_COLUMN = "api_key_enc"


def _column_exists(conn: sa.engine.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND table_name = :t AND column_name = :c"
            ),
            {"t": _TABLE, "c": _COLUMN},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _column_exists(conn):
        return
    set_lock_timeout(conn)
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.Text(), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn):
        return
    set_lock_timeout(conn)
    op.drop_column(_TABLE, _COLUMN)
