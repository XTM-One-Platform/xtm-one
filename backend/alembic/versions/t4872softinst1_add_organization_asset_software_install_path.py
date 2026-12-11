"""add organization_asset_software.install_path: where a software version is installed on the asset (#4872)

An upgrade case keyed on one file or bundle (a copy of ``7z.exe`` bundled in
another tool's folder) read every install of the product on the asset, so the
main install's version decided the asset's status. The endpoint syncs now store
the install paths their source reports (Defender ``diskPaths``) on each row; the
next sync fills the column, rows synced before it stay empty (no backfill guess).

A NOT NULL column with a constant default: metadata-only on PG 11+, no
rewrite. It follows the lock-safe recipe (idempotency probe,
``terminate_lock_holders``, ``set_lock_timeout``, guarded DDL) both ways.

Revision ID: t4872softinst1
Revises: t4827softmani1
Create Date: 2026-12-11 09:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "t4872softinst1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "t4827softmani1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organization_asset_software"
_COLUMN = "install_path"


def _column_exists(conn: sa.engine.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :table AND column_name = :column"
            ),
            {"table": _TABLE, "column": _COLUMN},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _column_exists(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} VARCHAR(1000) NOT NULL DEFAULT ''")


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
