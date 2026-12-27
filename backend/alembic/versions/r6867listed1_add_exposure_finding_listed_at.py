"""keep when a source last listed an exposure finding

A source that dates its findings itself says when it last detected one, which may be long ago while it still lists it
open. ``listed_at`` keeps the second, so the retention does not delete a finding the next read would write again (issue
#6867). Nullable, no default, no backfill: null is a source that gives no date of its own.

Lock profile: one metadata-only ``ADD COLUMN``.

Revision ID: r6867listed1
Revises: e6858ended01
Create Date: 2026-12-27 17:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "r6867listed1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "e6858ended01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_table(conn: sa.Connection) -> bool:
    return sa.inspect(conn).has_table("exposure_findings")


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        # Fresh install: create_all builds the table with the others.
        return
    terminate_lock_holders(conn, "exposure_findings")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE exposure_findings ADD COLUMN IF NOT EXISTS listed_at TIMESTAMPTZ")


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, "exposure_findings")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE exposure_findings DROP COLUMN IF EXISTS listed_at")
