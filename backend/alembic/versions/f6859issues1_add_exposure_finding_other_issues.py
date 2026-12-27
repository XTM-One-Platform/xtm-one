"""add the other source issues behind an exposure finding

A finding remembered one source issue only, so two issues of one flaw overwrote each other (issue #6859).
``other_issues`` holds the others by id. Nullable, no default, no backfill here: the next read or delivery of a
source writes it, and the findings an older build overwrote are rebuilt in the worker, by bounded batches
(``services/exposure_finding_issue_repair``).

Lock profile: one metadata-only ``ADD COLUMN`` on ``exposure_findings`` (no rewrite), then a partial index built in
place on a column every row holds null, so it indexes nothing yet.

Revision ID: f6859issues1
Revises: m6723missing1
Create Date: 2026-12-27 12:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "f6859issues1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "m6723missing1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "exposure_findings"
_COLUMN = "other_issues"
_INDEX = "ix_exposure_findings_other_issues"


def _present(conn: sa.Connection) -> bool | None:
    """Whether the column is there; ``None`` when the table is not (a fresh install builds it whole)."""
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return None
    return _COLUMN in {c["name"] for c in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    present = _present(conn)
    if present is None:
        return
    if not present:
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} JSONB")
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, _TABLE, f"USING gin ({_COLUMN}) WHERE {_COLUMN} IS NOT NULL")


def downgrade() -> None:
    conn = op.get_bind()
    if not _present(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
