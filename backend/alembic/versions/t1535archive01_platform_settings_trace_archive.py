"""platform_settings: opt-in trace archiving at the end of retention (#1535)

Four columns with constant defaults: a metadata-only change, no rewrite.

Revision ID: t1535archive01
Revises: x3286launch01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "t1535archive01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "x3286launch01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS: tuple[tuple[str, str], ...] = (
    ("trace_archive_enabled", "BOOLEAN NOT NULL DEFAULT false"),
    ("trace_archive_prefix", "VARCHAR(255) NOT NULL DEFAULT 'trace-archive/'"),
    ("trace_archive_retention_days", "INTEGER NOT NULL DEFAULT 365"),
    ("trace_archive_previous_prefixes", "JSON NOT NULL DEFAULT '[]'::json"),
)


def _present(conn) -> set[str] | None:
    inspector = sa.inspect(conn)
    if not inspector.has_table("platform_settings"):
        return None
    return {c["name"] for c in inspector.get_columns("platform_settings")}


def upgrade() -> None:
    conn = op.get_bind()
    present = _present(conn)
    if present is None or all(name in present for name, _ddl in _COLUMNS):
        return
    terminate_lock_holders(conn, "platform_settings")
    set_lock_timeout(conn)
    for name, ddl in _COLUMNS:
        op.execute(f"ALTER TABLE platform_settings ADD COLUMN IF NOT EXISTS {name} {ddl}")


def downgrade() -> None:
    conn = op.get_bind()
    present = _present(conn)
    if present is None or not any(name in present for name, _ddl in _COLUMNS):
        return
    terminate_lock_holders(conn, "platform_settings")
    set_lock_timeout(conn)
    for name, _ddl in _COLUMNS:
        op.execute(f"ALTER TABLE platform_settings DROP COLUMN IF EXISTS {name}")
