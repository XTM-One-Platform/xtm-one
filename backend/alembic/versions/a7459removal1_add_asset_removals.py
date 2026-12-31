"""add the removed asset records and the 30 day stale default (#7459)

* ``organization_asset_removals``: the asset records removed because no source had seen their asset for too long.
* ``signals_settings.settings.attack_surface.stale_after_days``: a stored 14 becomes 30. Every profile save wrote
  the former default of 14 into the settings, so a stored 14 cannot be told from one a person typed: it is read as
  the default. Any other value is kept.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - the table is created only when missing, the update matches no row twice.
* Lock-safe - a new empty table, and one small update on a table of one row per organization.
* Reversible - the downgrade drops the table. The former default is not written back: a 30 a person typed would
  be lost.

Revision ID: a7459removal1
Revises: g7468gitlabsrc1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "a7459removal1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "g7468gitlabsrc1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE, _SETTINGS = "organization_asset_removals", "signals_settings"


def upgrade() -> None:
    conn = op.get_bind()
    tables = sa.inspect(conn)
    if tables.has_table("organizations") and not tables.has_table(_TABLE):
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
            sa.Column("source", sa.String(80), nullable=False),
            sa.Column("external_id", sa.String(200), nullable=False),
            sa.Column("sync_id", sa.String(64), nullable=False, server_default=""),
            sa.Column("name", sa.String(200), nullable=False, server_default=""),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("removed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("blocks", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("gone_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("kept", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
            sa.UniqueConstraint("organization_id", "source", "external_id", name="uq_organization_asset_removals_ref"),
        )
    if tables.has_table(_SETTINGS):
        op.execute(
            "UPDATE signals_settings SET settings = jsonb_set(settings, '{attack_surface,stale_after_days}', '30'), "
            "revision = revision + 1, updated_at = now() "
            "WHERE settings #>> '{attack_surface,stale_after_days}' = '14'"
        )


def downgrade() -> None:
    conn = op.get_bind()
    if sa.inspect(conn).has_table(_TABLE):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.drop_table(_TABLE)
