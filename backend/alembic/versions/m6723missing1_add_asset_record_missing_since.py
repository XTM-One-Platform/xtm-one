"""add since when a source no longer returns an asset record

A sync that keeps the records its source no longer returns marks them (issue #6723):
``missing_since`` is the first complete read that came back without the record. Nullable, no
default, no backfill: the next complete read of each sync writes it, the next read that returns
the record clears it.

Lock profile: one metadata-only ``ADD COLUMN`` on ``organization_asset_records`` (no rewrite).

Revision ID: m6723missing1
Revises: a6768consult1
Create Date: 2026-12-26 17:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "m6723missing1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "a6768consult1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organization_asset_records"
_COLUMN = "missing_since"


def _present(conn: sa.Connection) -> bool | None:
    """Whether the column is there; ``None`` when the table is not (a fresh install builds it whole)."""
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return None
    return _COLUMN in {c["name"] for c in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    if _present(conn) is not False:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} TIMESTAMPTZ")


def downgrade() -> None:
    conn = op.get_bind()
    if not _present(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
