"""users.password_set_unlicensed_at: a password given to an SSO-only account without a licence

Set when an account that signs in only through an identity provider is given a
password, which only an unlicensed platform allows; once licensed again, that
password is refused (``core/sso_helpers.py``).

Lock safety: ``ADD COLUMN`` of a nullable column with no default is
catalogue-only (no table rewrite); guarded by an idempotency probe,
``terminate_lock_holders`` and ``set_lock_timeout``. Reversible: ``downgrade``
drops it.

Revision ID: z3612ssopwd01
Revises: z3611loginhist01
Create Date: 2026-12-07 18:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "z3612ssopwd01"
down_revision: str | None = "z3611loginhist01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "users"
_COLUMN = "password_set_unlicensed_at"


def upgrade() -> None:
    conn = op.get_bind()
    # Guarded: the migrations CI job runs upgrade twice.
    if column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    if not column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.drop_column(_TABLE, _COLUMN)
