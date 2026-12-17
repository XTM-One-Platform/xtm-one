"""integration_sign_in_handoffs: one designated person signs an integration in (#6106)

* ``integration_sign_in_handoffs``: one row per pending handoff (unique on
  ``integration_id``), cascading with its integration and its users. A new
  table, no backfill.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - the table is probed first.
* Lock-light - a new table takes no lock on an existing one beyond the
  foreign-key reference; ``set_lock_timeout`` before the DDL.
* Reversible - the downgrade drops the table.

Revision ID: i6106handoff1
Revises: c6055gateitem1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "i6106handoff1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "c6055gateitem1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "integration_sign_in_handoffs"


def upgrade() -> None:
    conn = op.get_bind()
    if sa.inspect(conn).has_table(_TABLE):
        return
    set_lock_timeout(conn)
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "integration_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("integrations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "signer_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "requested_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("requested_by_agent_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("message", sa.String(1000), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("integration_id", name="uq_integration_sign_in_handoffs_integration"),
    )
    op.create_index("ix_integration_sign_in_handoffs_signer", _TABLE, ["signer_user_id"])
    op.create_index("ix_integration_sign_in_handoffs_expires_at", _TABLE, ["expires_at"])


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    set_lock_timeout(conn)
    op.drop_table(_TABLE)
