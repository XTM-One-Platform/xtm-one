"""Add evaluation_runs.variant_id and variant_snapshot: the variant a run ran (#4614).

``variant_id`` is NULL for the agent as configured (every run stored before
this migration), with no foreign key and no index, as ``placebo_comparison_id``:
a run never reads the variant's row, and its variant is read with the run.
``variant_snapshot`` is the variant as resolved when the run was created
(dev-docs/evaluation-variants.md, D7).

Two nullable columns (metadata-only, no rewrite, no backfill), behind the
canonical recipe: idempotency probe -> terminate_lock_holders -> set_lock_timeout
-> guarded DDL.

Revision ID: v4614runvar1
Revises: v4614evalvar1
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "v4614runvar1"
down_revision: str | None = "v4614evalvar1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns(conn: sa.engine.Connection) -> set[str]:
    return set(
        conn.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND table_name = 'evaluation_runs' AND column_name IN ('variant_id', 'variant_snapshot')"
            )
        ).scalars()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _columns(conn) == {"variant_id", "variant_snapshot"}:
        return
    terminate_lock_holders(conn, "evaluation_runs")
    set_lock_timeout(conn)
    op.execute(
        "ALTER TABLE evaluation_runs ADD COLUMN IF NOT EXISTS variant_id UUID, "
        "ADD COLUMN IF NOT EXISTS variant_snapshot JSONB"
    )


def downgrade() -> None:
    conn = op.get_bind()
    if not _columns(conn):
        return
    terminate_lock_holders(conn, "evaluation_runs")
    set_lock_timeout(conn)
    op.execute(
        "ALTER TABLE evaluation_runs DROP COLUMN IF EXISTS variant_snapshot, DROP COLUMN IF EXISTS variant_id"
    )
