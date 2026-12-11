"""Add ctem_added_sources: the signal sources a person added (#4686, S1c refinement).

One new table, no change to an existing one and no row written: the recording
points keep reading ``signal_sources.excluded`` / ``included`` /
``excluded_integrations`` and the intake switches (``exposure_intake``) until the
slice that writes the sources and routes effective at upgrade, so no CTEM signal
is created or changed by this revision.

Idempotent: the table is created only when absent. It carries a foreign key to
``organizations``, so CREATE TABLE runs under ``set_lock_timeout``
(dev-docs/reference/migrations-safety.md); no ``terminate_lock_holders``.

Revision ID: s4686addsrc1
Revises: r4686sigroute1
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "s4686addsrc1"
down_revision: str | None = "r4686sigroute1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _table_exists(conn: sa.engine.Connection, table: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": table},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _table_exists(conn, "ctem_added_sources"):
        return
    set_lock_timeout(conn)
    op.create_table(
        "ctem_added_sources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("integration_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("origin", sa.String(20), nullable=False, server_default="person"),
        sa.Column("created_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "organization_id", "provider", "integration_id", name="uq_ctem_added_sources_provider_integration"
        ),
        sa.CheckConstraint("origin IN ('person', 'migration')", name="ck_ctem_added_sources_origin_valid"),
    )


def downgrade() -> None:
    conn = op.get_bind()
    set_lock_timeout(conn)
    if _table_exists(conn, "ctem_added_sources"):
        op.drop_table("ctem_added_sources")
