"""exposure findings carry their inventory asset (#5204)

Adds ``exposure_findings.asset_id`` (the canonical inventory asset the finding
is on) and ``exposure_findings.asset_linked_at`` (when that link was last
resolved, ``NULL``: never tried), and the index the asset and asset group pages
read (``organization_id, asset_id, state, last_seen_at``).

``asset_id`` carries no foreign key on purpose: the canonical store is
rewritten by delete-and-insert keeping its asset ids, so ``ON DELETE SET NULL``
would drop every link at each rebuild (``models/exposure_finding.py``).

No backfill here (rule 4): every existing row reads ``asset_linked_at`` NULL,
which the retention keeps and the hourly findings pass links, a bounded batch
per organization (``services/exposure_finding_assets.link_pending``).

Lock profile: two nullable columns without a default are a catalog change
(no table rewrite), each under ``terminate_lock_holders`` and
``set_lock_timeout`` (rule 5); the index is built with
``create_index_in_place`` in an autocommit block. Downgrade drops the index and
both columns.

Revision ID: e5204findasset1
Revises: r5157ctemroles01
Create Date: 2026-12-12 16:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, create_index_in_place,
                                    set_lock_timeout, terminate_lock_holders)

revision: str = "e5204findasset1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r5157ctemroles01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "exposure_findings"
_INDEX = "ix_exposure_findings_org_asset"
_COLUMNS: tuple[tuple[str, str], ...] = (
    ("asset_id", "UUID"),
    ("asset_linked_at", "TIMESTAMP WITH TIME ZONE"),
)


def _has_table(conn: sa.engine.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n"
            ),
            {"n": name},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _TABLE):
        return
    for column, coltype in _COLUMNS:
        if column_exists(conn, _TABLE, column):
            continue
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {column} {coltype}"))
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, _TABLE, "(organization_id, asset_id, state, last_seen_at)")


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_INDEX}"))
    for column, _coltype in reversed(_COLUMNS):
        if column_exists(conn, _TABLE, column):
            terminate_lock_holders(conn, _TABLE)
            set_lock_timeout(conn)
            op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {column}"))
