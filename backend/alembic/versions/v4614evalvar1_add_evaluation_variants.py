"""Add evaluation_variants: named lists of changes to one agent of an evaluation (#4614).

A variant is applied at run time through the run's evaluation overrides, never
by copying or editing the agent (dev-docs/evaluation-variants.md, D1, D5). One
new table, no change to an existing one, no row written.

Idempotent: the table is created only when absent. It carries foreign keys to
existing tables (evaluations, agents), so the CREATE TABLE runs under
``set_lock_timeout`` (dev-docs/reference/migrations-safety.md); no
``terminate_lock_holders``: the referenced tables' lock does not conflict with readers.

Revision ID: v4614evalvar1
Revises: e4642expfind1
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "v4614evalvar1"
down_revision: str | None = "e4642expfind1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "evaluation_variants"


def _table_exists(conn: sa.engine.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": _TABLE},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _table_exists(conn):
        return
    set_lock_timeout(conn)
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "evaluation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("evaluations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "agent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("changes", postgresql.JSONB(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("position", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("evaluation_id", "agent_id", "name", name="uq_evaluation_variants_agent_name"),
    )
    op.create_index("ix_evaluation_variants_evaluation_id", _TABLE, ["evaluation_id"])
    op.create_index("ix_evaluation_variants_agent_id", _TABLE, ["agent_id"])


def downgrade() -> None:
    conn = op.get_bind()
    if not _table_exists(conn):
        return
    set_lock_timeout(conn)
    op.drop_table(_TABLE)
