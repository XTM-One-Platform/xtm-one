"""add ctem_crypto_inventories: cryptographic components per asset and source (#3976)

A fresh table: an existing tenant has no row, so nothing it reads changes until a
discovery source stores its first inventory.

Revision ID: c3976cbom01
Revises: s3910softeco01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "c3976cbom01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s3910softeco01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_crypto_inventories"


def upgrade() -> None:
    conn = op.get_bind()
    if sa.inspect(conn).has_table(_TABLE):
        return
    # A new table: its foreign key takes a brief lock on organizations, so the belt alone
    # (no lock holder to end), as dev-docs/reference/migrations-safety.md describes.
    set_lock_timeout(conn)
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("asset_ref", sa.String(300), nullable=False),
        sa.Column("components", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("organization_id", "source", "asset_ref", name="uq_ctem_crypto_inventories_ref"),
    )
    op.create_index("ix_ctem_crypto_inventories_org", _TABLE, ["organization_id"])


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    set_lock_timeout(conn)
    op.drop_table(_TABLE)
