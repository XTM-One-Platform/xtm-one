"""add the three-tier visibility column set to training_jobs

Training jobs become shareable, company-managed and transferable like the
evaluations and datasets they come from (``dev-docs/training.md`` > Access):
the Training page lists the caller's own jobs, those shared with them and the
company-managed ones, ``scope=all`` every job.

Every job that exists was listed for every administrator: it is made
company-managed, so no one loses sight of a job, without an UPDATE. The column
is added with the constant default ``true`` (metadata-only on PG 11+, every
existing row reads it), then the default becomes ``false`` for new rows, the
model's ``server_default``. The other columns are nullable or carry a constant
default.

Lock profile: metadata-only ALTERs, but they take ACCESS EXCLUSIVE on
``training_jobs``, read by every Training page and runner report. Canonical
pre-flight: idempotency probe -> terminate_lock_holders -> set_lock_timeout ->
guarded DDL.

Revision ID: t4090trvis01
Revises: d3943declint01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "t4090trvis01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "d3943declint01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "training_jobs"
# ``is_company_managed`` is handled on its own: existing rows read ``true``.
_COLUMNS = {
    "shared_group_ids": "JSON",
    "shared_group_permissions": "JSON",
    "shared_user_ids": "JSON",
    "shared_user_permissions": "JSON",
    "access_restricted": "BOOLEAN NOT NULL DEFAULT false",
}
_ALL_COLUMNS = ("is_company_managed", *_COLUMNS)


def _column_exists(conn, table: str, column: str) -> bool:
    # Scoped to the active schema: information_schema.columns spans every
    # schema, and a same-named table elsewhere must not skip the ADD COLUMN.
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
    missing = [name for name in _ALL_COLUMNS if not _column_exists(conn, _TABLE, name)]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    if "is_company_managed" in missing:
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS is_company_managed BOOLEAN NOT NULL DEFAULT true")
        op.execute(f"ALTER TABLE {_TABLE} ALTER COLUMN is_company_managed SET DEFAULT false")
    for name in missing:
        if name in _COLUMNS:
            op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {name} {_COLUMNS[name]}")


def downgrade() -> None:
    conn = op.get_bind()
    present = [name for name in _ALL_COLUMNS if _column_exists(conn, _TABLE, name)]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in present:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {name}")
