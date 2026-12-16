"""drop organization_context_categories: the category selection is gone (#5929)

The organization context preloaded no category since #2443; the three columns
(platform settings, agent, assignment) were stored and ignored for one release.
Nothing reads them any more: the organization context is the identity block and
``get_organization``, which pages the profile's own lists on demand. The stored
selections go with the columns.

``DROP COLUMN`` is metadata-only on PG but takes an ACCESS EXCLUSIVE lock, so the
canonical lock-safe recipe applies per table: idempotency probe ->
terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Rolling-deploy safety: the previous release names the column in its ORM model;
a replica still running it between this migration and its restart reads a
column that no longer exists on those three tables. Accepted as in
``a2a2intmodel1``: it self-heals at the restart the pre-upgrade Job precedes,
and no data is at risk (the values had no reader).

The downgrade re-adds the three columns with their former shapes (platform
settings NOT NULL default ``[]``, agent and assignment nullable); the dropped
selections are not restored, and nothing would read them.

Revision ID: o5929orgcats02
Revises: a5583assetown01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "o5929orgcats02"
down_revision: str | None = "a5583assetown01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMN = "organization_context_categories"
#: Each table with the column definition the downgrade re-adds.
_TABLES: tuple[tuple[str, str], ...] = (
    ("platform_settings", "JSON NOT NULL DEFAULT '[]'::json"),
    ("agents", "JSON"),
    ("assignments", "JSON"),
)


def _column_exists(conn: sa.Connection, table: str, column: str) -> bool:
    # Scoped to the active schema: information_schema.columns spans all of them.
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :table AND column_name = :column"
            ),
            {"table": table, "column": column},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    for table, _definition in _TABLES:
        if not _column_exists(conn, table, _COLUMN):
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {_COLUMN}")


def downgrade() -> None:
    conn = op.get_bind()
    for table, definition in _TABLES:
        if _column_exists(conn, table, _COLUMN):
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {_COLUMN} {definition}")
