"""Add exposure_findings and exposure_intake: the findings layer apart from the CTEM routing (#4642).

Two new tables, no change to an existing one. ``exposure_intake`` holds the
intake switch of an integration; the migration writes no row: an integration
with no row is on, so every connected integration keeps feeding on the day this
ships, and ``signal_sources.excluded`` / ``excluded_integrations`` keep their
routing meaning untouched. No CTEM signal is created or changed by it.

Idempotent: each table is created only when absent. Both carry a foreign key to an
existing table (organizations, integrations), so each CREATE TABLE runs under
``set_lock_timeout`` (dev-docs/reference/migrations-safety.md); no
``terminate_lock_holders``: the referenced tables' lock does not conflict with readers.

Revision ID: e4642expfind1
Revises: c4629casechat1
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "e4642expfind1"
down_revision: str | None = "c4629casechat1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = "'vulnerability', 'code_flaw', 'secret', 'misconfiguration', 'exposure'"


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
    if _table_exists(conn, "exposure_findings") and _table_exists(conn, "exposure_intake"):
        return
    set_lock_timeout(conn)
    if not _table_exists(conn, "exposure_findings"):
        op.create_table(
            "exposure_findings",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "organization_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("source_provider", sa.String(40), nullable=False),
            sa.Column("source_kind", sa.String(20), nullable=False, server_default=""),
            sa.Column("integration_id", sa.String(64), nullable=False, server_default=""),
            sa.Column("asset_key", sa.String(300), nullable=False),
            sa.Column("finding_key", sa.String(300), nullable=False),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("severity", sa.String(20), nullable=True),
            sa.Column("cvss", sa.Float(), nullable=True),
            sa.Column("epss", sa.Float(), nullable=True),
            sa.Column("kev", sa.Boolean(), nullable=True),
            sa.Column("fix_available", sa.Boolean(), nullable=True),
            sa.Column("installed_version", sa.String(200), nullable=True),
            sa.Column("fixed_version", sa.String(200), nullable=True),
            sa.Column("state", sa.String(10), nullable=False, server_default="open"),
            sa.Column("title", sa.String(300), nullable=True),
            sa.Column("source_link", sa.String(1000), nullable=True),
            sa.Column("external_id", sa.String(300), nullable=True),
            sa.Column("secret_fingerprint", sa.String(64), nullable=True),
            sa.Column("identity_keys", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("asset_quality", sa.String(10), nullable=False, server_default="weak"),
            sa.Column("trigger_path", sa.String(30), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("fixed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint(
                "organization_id",
                "source_provider",
                "integration_id",
                "asset_key",
                "finding_key",
                name="uq_exposure_findings_source_asset_finding",
            ),
            sa.CheckConstraint(f"kind IN ({_KINDS})", name="ck_exposure_findings_kind_valid"),
            sa.CheckConstraint("state IN ('open', 'fixed')", name="ck_exposure_findings_state_valid"),
            sa.CheckConstraint("asset_quality IN ('stable', 'weak')", name="ck_exposure_findings_asset_quality_valid"),
        )
        op.create_index(
            "ix_exposure_findings_org_last_seen", "exposure_findings", ["organization_id", "last_seen_at", "id"]
        )
        op.create_index(
            "ix_exposure_findings_org_source", "exposure_findings", ["organization_id", "source_provider", "state"]
        )
        op.create_index("ix_exposure_findings_last_used", "exposure_findings", ["last_used_at"])
    if not _table_exists(conn, "exposure_intake"):
        op.create_table(
            "exposure_intake",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "integration_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("integrations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("provider", sa.String(40), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("changed_by", sa.String(64), nullable=True),
            sa.Column("state", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("integration_id", name="uq_exposure_intake_integration"),
        )


def downgrade() -> None:
    conn = op.get_bind()
    set_lock_timeout(conn)
    if _table_exists(conn, "exposure_intake"):
        op.drop_table("exposure_intake")
    if _table_exists(conn, "exposure_findings"):
        op.drop_table("exposure_findings")
