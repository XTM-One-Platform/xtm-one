"""organization profile as one row per organization, edited in place (#5187)

Adds ``organization_profiles`` (``models/organization_context.py``): one row per
organization with a ``revision`` that rises on every save. Each organization's
latest ``organization_context_versions`` row becomes its profile row (revision =
that version number, so a client holding the number reads the same value),
the ``onboarding_skipped`` key of the removed chat onboarding is dropped from
the stored JSON, and the sources ``draft`` and ``ai_draft`` of the removed
drafts read ``import`` and ``api``. Then ``organization_context_versions`` (the
version history), ``organization_context_proposals`` (the chat proposals) and
the first-login setup prompt columns of ``platform_settings``
(``organization_setup_prompted_at``, ``organization_setup_prompted_by_user_id``,
``organization_setup_prompt_outcome``, ``setup_prompt_version``) are dropped;
``setup_prompt_progress`` stays (the guided CTEM loop setup).

The copy is bounded: one row per organization, one statement per organization,
each committed on its own (rule 4). Lock profile: every lock-taking DDL runs
under ``terminate_lock_holders`` and ``set_lock_timeout`` (rule 5).

Downgrade recreates the three dropped tables and columns empty, then writes
each profile row back as version ``revision`` of its organization: the history
of earlier versions, the proposals and the setup prompt answers are not
restored (they were deleted by the upgrade).

Revision ID: p5187orgprof01
Revises: u5243defview01
Create Date: 2026-12-12 13:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (DEFAULT_LOCK_TIMEOUT, column_exists,
                                    set_lock_timeout, terminate_lock_holders)
from sqlalchemy.dialects import postgresql

revision: str = "p5187orgprof01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5243defview01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROFILES = "organization_profiles"
_VERSIONS = "organization_context_versions"
_PROPOSALS = "organization_context_proposals"
_SETUP_COLUMNS: tuple[tuple[str, str], ...] = (
    ("organization_setup_prompted_at", "TIMESTAMP WITH TIME ZONE"),
    ("organization_setup_prompted_by_user_id", "UUID"),
    ("organization_setup_prompt_outcome", "VARCHAR(20)"),
    ("setup_prompt_version", "VARCHAR(40)"),
)

# The latest version of one organization becomes its profile row; the removed onboarding key leaves the JSON.
_COPY = """
    INSERT INTO organization_profiles (id, organization_id, revision, profile, source, sources, author_user_id,
                                       created_at, updated_at)
    SELECT gen_random_uuid(), v.organization_id, v.version, v.profile - 'onboarding_skipped',
           CASE v.source WHEN 'draft' THEN 'import' WHEN 'ai_draft' THEN 'api' ELSE v.source END,
           v.sources, v.author_user_id, first.created_at, v.created_at
    FROM organization_context_versions v
    JOIN LATERAL (
        SELECT min(f.created_at) AS created_at FROM organization_context_versions f
        WHERE f.organization_id = v.organization_id
    ) first ON true
    WHERE v.organization_id = :org
    ORDER BY v.version DESC
    LIMIT 1
    ON CONFLICT (organization_id) DO NOTHING
"""

_COPY_BACK = """
    INSERT INTO organization_context_versions (id, organization_id, version, profile, source, sources,
                                               author_user_id, created_at)
    SELECT gen_random_uuid(), p.organization_id, p.revision, p.profile,
           CASE p.source WHEN 'import' THEN 'draft' ELSE p.source END,
           p.sources, p.author_user_id, p.updated_at
    FROM organization_profiles p
    ON CONFLICT DO NOTHING
"""


def _has_table(conn: sa.engine.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n"
            ),
            {"n": name},
        ).scalar()
    )


def copy_latest_versions(conn: sa.engine.Connection) -> int:
    """Each organization's latest version as its profile row, one committed statement per organization.

    Meant for an autocommit connection: ``lock_timeout`` is set for the session and put back afterwards.
    A row already there is kept, so a re-run copies nothing twice.
    """
    if not (_has_table(conn, _VERSIONS) and _has_table(conn, _PROFILES)):
        return 0
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    written = 0
    try:
        orgs = conn.execute(
            sa.text("SELECT DISTINCT organization_id FROM organization_context_versions ORDER BY 1")
        ).all()
        for (org,) in orgs:
            written += conn.execute(sa.text(_COPY), {"org": org}).rowcount or 0
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    return written


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _PROFILES):
        terminate_lock_holders(conn, "organizations")
        set_lock_timeout(conn)
        op.create_table(
            _PROFILES,
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "organization_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("organizations.id", ondelete="CASCADE", name="fk_organization_profiles_organization_id"),
                nullable=False,
            ),
            sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("profile", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
            sa.Column("source", sa.String(16), nullable=False, server_default=sa.text("'form'")),
            sa.Column("sources", postgresql.JSONB(), nullable=True),
            sa.Column("author_user_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.CheckConstraint("source IN ('form', 'api', 'import')", name="ck_organization_profiles_source_valid"),
        )
        op.create_index("uq_organization_profiles_organization_id", _PROFILES, ["organization_id"], unique=True)
    # Commits the CREATE TABLE first: each organization's copy is its own short transaction.
    with op.get_context().autocommit_block():
        copy_latest_versions(op.get_bind())
    conn = op.get_bind()
    for table in (_PROPOSALS, _VERSIONS):
        if _has_table(conn, table):
            terminate_lock_holders(conn, table)
            set_lock_timeout(conn)
            op.execute(f"DROP TABLE IF EXISTS {table}")
    if any(column_exists(conn, "platform_settings", name) for name, _type in _SETUP_COLUMNS):
        terminate_lock_holders(conn, "platform_settings")
        set_lock_timeout(conn)
        for name, _type in _SETUP_COLUMNS:
            op.execute(f"ALTER TABLE platform_settings DROP COLUMN IF EXISTS {name}")


def downgrade() -> None:
    conn = op.get_bind()
    if not column_exists(conn, "platform_settings", _SETUP_COLUMNS[0][0]):
        terminate_lock_holders(conn, "platform_settings")
        set_lock_timeout(conn)
        for name, sql_type in _SETUP_COLUMNS:
            op.execute(f"ALTER TABLE platform_settings ADD COLUMN IF NOT EXISTS {name} {sql_type}")
    if not _has_table(conn, _VERSIONS):
        terminate_lock_holders(conn, "organizations")
        set_lock_timeout(conn)
        op.create_table(
            _VERSIONS,
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "organization_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey(
                    "organizations.id", ondelete="CASCADE", name="fk_organization_context_versions_organization_id"
                ),
                nullable=False,
            ),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("profile", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
            sa.Column("source", sa.String(16), nullable=False, server_default=sa.text("'form'")),
            sa.Column("sources", postgresql.JSONB(), nullable=True),
            sa.Column("author_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.CheckConstraint(
                "source IN ('form', 'draft', 'api', 'ai_draft')", name="ck_organization_context_versions_source_valid"
            ),
        )
        op.create_index(
            "uq_organization_context_versions_org_version", _VERSIONS, ["organization_id", "version"], unique=True
        )
    if not _has_table(conn, _PROPOSALS):
        set_lock_timeout(conn)
        op.create_table(
            _PROPOSALS,
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "organization_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey(
                    "organizations.id", ondelete="CASCADE", name="fk_organization_context_proposals_organization_id"
                ),
                nullable=True,
            ),
            sa.Column("kind", sa.String(16), nullable=False, server_default=sa.text("'fields'")),
            sa.Column("proposals", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
            sa.Column("based_on_version", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default=sa.text("'pending'")),
            sa.Column("author_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
            sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "decided_by_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")
            ),
            sa.CheckConstraint(
                "kind IN ('fields', 'new_tracked')", name="ck_organization_context_proposals_kind_valid"
            ),
            sa.CheckConstraint(
                "status IN ('pending', 'accepted', 'rejected')", name="ck_organization_context_proposals_status_valid"
            ),
        )
        op.create_index("ix_organization_context_proposals_status_created", _PROPOSALS, ["status", "created_at"])
    if _has_table(conn, _PROFILES):
        # One row per organization: bounded. The history before the upgrade is not restored.
        op.execute(_COPY_BACK)
        terminate_lock_holders(conn, _PROFILES)
        set_lock_timeout(conn)
        op.execute(f"DROP TABLE IF EXISTS {_PROFILES}")
