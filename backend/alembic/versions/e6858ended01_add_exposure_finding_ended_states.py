"""let an exposure finding end ignored or deleted at its source

A finding left the open state as ``fixed`` only, so one its source ignored or deleted read as a remediation (issue
#6858). The state takes two more values, and ``ended_issues`` keeps the issues that left a finding several stand
behind (id -> state), so one that opens again is found. Nullable, no default, no backfill.

Lock profile: one metadata-only ``ADD COLUMN`` and the check constraint swapped ``NOT VALID`` (no scan) in one short
transaction, then validated on its own (``SHARE UPDATE EXCLUSIVE``: reads and writes go on). The partial index is built
in place on a column every row holds null, so it indexes nothing yet.

Revision ID: e6858ended01
Revises: r6869duesetby1
Create Date: 2026-12-27 14:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "e6858ended01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r6869duesetby1"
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
    op.execute("ALTER TABLE exposure_findings ADD COLUMN IF NOT EXISTS ended_issues JSONB")
    op.execute("ALTER TABLE exposure_findings DROP CONSTRAINT IF EXISTS ck_exposure_findings_state_valid")
    op.execute(
        "ALTER TABLE exposure_findings ADD CONSTRAINT ck_exposure_findings_state_valid"
        " CHECK (state IN ('open', 'ignored', 'deleted', 'fixed')) NOT VALID"
    )
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE exposure_findings VALIDATE CONSTRAINT ck_exposure_findings_state_valid")
        create_index_in_place(
            conn,
            "ix_exposure_findings_ended_issues",
            "exposure_findings",
            "USING gin (ended_issues) WHERE ended_issues IS NOT NULL",
        )


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, "exposure_findings")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE exposure_findings DROP CONSTRAINT IF EXISTS ck_exposure_findings_state_valid")
    op.execute("UPDATE exposure_findings SET state = 'fixed' WHERE state IN ('ignored', 'deleted')")
    op.execute(
        "ALTER TABLE exposure_findings ADD CONSTRAINT ck_exposure_findings_state_valid"
        " CHECK (state IN ('open', 'fixed'))"
    )
    op.execute("ALTER TABLE exposure_findings DROP COLUMN IF EXISTS ended_issues")
