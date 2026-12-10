"""Add ctem_signal_routes: explicit routing of signal sources to CTEM trigger paths (#4686).

One new table, no change to an existing one and no row written: the recording
points keep reading ``signal_sources.excluded`` / ``included`` /
``excluded_integrations`` until the configuration pages of #4686 write routes,
so no CTEM signal is created or changed by this revision. The routes effective
today are written from the profile by ``services/ctem_signal_routes.routes_from_profile``
in the slice that moves the recording points onto the routes.

Idempotent: the table is created only when absent. It carries a foreign key to
``organizations``, so CREATE TABLE runs under ``set_lock_timeout``
(dev-docs/reference/migrations-safety.md); no ``terminate_lock_holders``.

Revision ID: r4686sigroute1
Revises: e4642expfind1
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "r4686sigroute1"
down_revision: str | None = "e4642expfind1"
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
    if _table_exists(conn, "ctem_signal_routes"):
        return
    set_lock_timeout(conn)
    op.create_table(
        "ctem_signal_routes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trigger_path", sa.String(30), nullable=False),
        sa.Column("source_key", sa.String(140), nullable=False),
        sa.Column("integration_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("origin", sa.String(20), nullable=False, server_default="person"),
        sa.Column("created_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "organization_id",
            "trigger_path",
            "source_key",
            "integration_id",
            name="uq_ctem_signal_routes_path_source_integration",
        ),
        sa.CheckConstraint("origin IN ('person', 'migration')", name="ck_ctem_signal_routes_origin_valid"),
    )
    op.create_index("ix_ctem_signal_routes_org_source", "ctem_signal_routes", ["organization_id", "source_key"])


def downgrade() -> None:
    conn = op.get_bind()
    set_lock_timeout(conn)
    if _table_exists(conn, "ctem_signal_routes"):
        op.drop_table("ctem_signal_routes")
