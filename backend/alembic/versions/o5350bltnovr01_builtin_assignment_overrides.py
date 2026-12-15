"""built-in overrides: operator settings, skill notes and operator assignments kept across boots

#5350: a built-in assignment is rewritten from its seed on every boot, so an operator's
tuning of its execution settings (concurrency, iteration, time and wait budgets, retries)
was refused or lost at the next restart. This table keeps those values apart from the
seeded row, keyed like the seed's upsert (built-in agent slug + assignment name); the
seed lays them back over the row after each rewrite.

It also adds two nullable / defaulted columns the seed never writes:
``agent_skills.customer_notes`` (the organization notes appended to a built-in skill at
load time, slice 2) and ``assignments.operator_added`` (an assignment an operator added
to a built-in agent, which the seed's stale pass keeps, slice 3).

Lock profile: one CREATE TABLE of a new table, then two metadata-only ADD COLUMN
(nullable, or a constant server default) under ``terminate_lock_holders`` and
``set_lock_timeout``. Idempotent: each step is probed first (fresh installs run
``create_all`` + ``stamp head``). Downgrade drops the columns and the table.

Revision ID: o5350bltnovr01
Revises: v5308once01
Create Date: 2026-12-13 19:20:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, set_lock_timeout,
                                    terminate_lock_holders)
from sqlalchemy.dialects import postgresql

revision: str = "o5350bltnovr01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "v5308once01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "builtin_assignment_overrides"


def _has_table(conn: sa.engine.Connection) -> bool:
    return bool(sa.inspect(conn).has_table(_TABLE))


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        _create_table(conn)
    if not column_exists(conn, "agent_skills", "customer_notes"):
        terminate_lock_holders(conn, "agent_skills")
        set_lock_timeout(conn)
        op.add_column("agent_skills", sa.Column("customer_notes", sa.Text(), nullable=True))
    if not column_exists(conn, "assignments", "operator_added"):
        terminate_lock_holders(conn, "assignments")
        set_lock_timeout(conn)
        op.add_column(
            "assignments",
            sa.Column("operator_added", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )


def _create_table(conn: sa.engine.Connection) -> None:
    set_lock_timeout(conn)
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("agent_slug", sa.String(255), nullable=False),
        sa.Column("assignment_name", sa.String(255), nullable=False),
        sa.Column("overrides", postgresql.JSON(), nullable=False),
        sa.Column("updated_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("agent_slug", "assignment_name", name="uq_builtin_assignment_overrides_key"),
    )


def downgrade() -> None:
    conn = op.get_bind()
    for table, column in (("assignments", "operator_added"), ("agent_skills", "customer_notes")):
        if column_exists(conn, table, column):
            terminate_lock_holders(conn, table)
            set_lock_timeout(conn)
            op.drop_column(table, column)
    if _has_table(conn):
        set_lock_timeout(conn)
        op.drop_table(_TABLE)
