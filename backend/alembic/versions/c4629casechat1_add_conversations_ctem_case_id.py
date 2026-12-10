"""Add conversations.ctem_case_id: the CTEM case a case page "Chat" conversation is about.

The case page opens a conversation with the agent that runs the case (#4629):
``conversations.ctem_case_id`` is the binding, the twin of ``fleet_id``,
``presentation_id``, ``video_project_id`` and ``custom_dashboard_id``. No foreign
key and no index, for the same reasons: ``conversations`` is the hottest table
and the code needs neither (a deleted case leaves an ordinary chat).

One nullable column (metadata-only), behind the canonical recipe: idempotency
probe -> terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Revision ID: c4629casechat1
Revises: u4524sigsubj1
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "c4629casechat1"
down_revision: str | None = "u4524sigsubj1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _column_exists(conn: sa.engine.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND table_name = 'conversations' AND column_name = 'ctem_case_id'"
            )
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _column_exists(conn):
        return
    terminate_lock_holders(conn, "conversations")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS ctem_case_id UUID")


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn):
        return
    terminate_lock_holders(conn, "conversations")
    set_lock_timeout(conn)
    op.execute("ALTER TABLE conversations DROP COLUMN IF EXISTS ctem_case_id")
