"""add the hold dates of an exposure finding its source stopped listing

A finding its source no longer lists while its device sent no newer data is held, not marked
fixed (issue #6632): ``held_at`` since when, ``silent_since`` the device's last contact,
``returned_at`` the first data of a device back from silence. Nullable, no default, no backfill:
the next read of the source fills them, the rows an earlier build marked fixed on silence included.

Lock profile: three metadata-only ``ADD COLUMN`` on ``exposure_findings`` (no rewrite).

Revision ID: h6632fhold01
Revises: h6606mahold01
Create Date: 2026-12-25 11:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "h6632fhold01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "h6606mahold01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "exposure_findings"
_COLUMNS = ("held_at", "silent_since", "returned_at")


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return
    present = {c["name"] for c in inspector.get_columns(_TABLE)}
    missing = [name for name in _COLUMNS if name not in present]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in missing:
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {name} TIMESTAMPTZ")


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return
    present = {c["name"] for c in inspector.get_columns(_TABLE)}
    held = [name for name in _COLUMNS if name in present]
    if not held:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in held:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {name}")
