"""asset and asset group owners reference an XTM One user or group (#5150, slice 1 of #5147)

Adds ``organization_asset_owners`` (``models/organization_asset_owner.py``): one
row per owned asset (by its ``canonical_key``) or asset group (by its id), the
owner a user or a platform group, set by a person or suggested by a source.

The text owners of before are converted as suggestions, one organization per
statement and committed on its own (rule 4, no unbounded backfill in one
transaction): an asset group's ``fields.owner`` and a hand-written or
suite-platform record's ``owner`` (never an endpoint manager's or an EDR's,
which name the device user) become a user owner when the text is an active
user's email, a group owner when it is a platform group's name, else an
unresolved suggestion an administrator maps. A row already there is kept
(``ON CONFLICT DO NOTHING``), so a re-run converts nothing twice. The text
columns are left as they are; the readers move to the references in the next
slices.

Lock profile: the new table's foreign key to ``organizations`` takes a lock
there, so the ``CREATE TABLE`` runs under ``set_lock_timeout`` (rule 5); no
foreign key to ``users`` or ``groups`` (rule 4). Downgrade drops the table.

Revision ID: o5150assetown01
Revises: s5136findscope1
Create Date: 2026-12-12 08:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT, set_lock_timeout

revision: str = "o5150assetown01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5136findscope1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organization_asset_owners"
#: Record sources whose ``owner`` is the device user, never an owner (endpoint managers and EDRs).
#: A frozen copy of ``organization_asset_owners.DEVICE_USER_SOURCES`` at this revision.
_DEVICE_USER_SOURCES = ("intune", "tanium", "defender", "crowdstrike", "sentinelone")

# The owner a text names: an active user by email, else a platform group by name.
_INSERT = """
    INSERT INTO organization_asset_owners (id, organization_id, subject_kind, subject_key, owner_user_id, owner_group_id,
                          origin, suggested_by, unresolved, set_by)
    SELECT gen_random_uuid(), CAST(:org AS uuid), src.kind, src.key,
           CASE WHEN mu.id IS NOT NULL THEN mu.id END,
           CASE WHEN mu.id IS NULL THEN mg.id END,
           'suggestion', 'text owner',
           CASE WHEN mu.id IS NULL AND mg.id IS NULL THEN left(src.text, 200) ELSE '' END,
           'migration o5150assetown01'
    FROM (
        SELECT DISTINCT ON (kind, key) kind, key, text FROM (
            SELECT 'asset_group' AS kind, g.id::text AS key, btrim(g.fields->>'owner') AS text, 0 AS rank
            FROM organization_asset_groups g
            WHERE g.organization_id = CAST(:org AS uuid) AND coalesce(btrim(g.fields->>'owner'), '') <> ''
            UNION ALL
            SELECT 'asset', a.canonical_key, btrim(r.owner),
                   CASE WHEN r.source IN ('manual', 'csv', 'api') THEN 0 ELSE 1 END
            FROM organization_asset_records r
            JOIN organization_assets a ON a.id = r.asset_id
            WHERE r.organization_id = CAST(:org AS uuid) AND btrim(r.owner) <> ''
              AND r.source <> ALL(:device_sources)
        ) owners
        ORDER BY kind, key, rank, text
    ) src
    LEFT JOIN LATERAL (
        SELECT u.id FROM users u
        WHERE position('@' in src.text) > 0 AND lower(u.email) = lower(src.text) AND u.is_active
        LIMIT 1
    ) mu ON true
    LEFT JOIN LATERAL (
        SELECT g.id FROM groups g WHERE lower(g.name) = lower(src.text) LIMIT 1
    ) mg ON true

    ON CONFLICT ON CONSTRAINT uq_organization_asset_owners_subject DO NOTHING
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


def convert_text_owners(conn: sa.engine.Connection) -> int:
    """Convert every organization's text owners, one committed statement per organization; rows written.

    Meant for an autocommit connection: ``lock_timeout`` is set for the session and put back afterwards.
    """
    needed = ("organizations", "organization_asset_groups", "organization_asset_records", "organization_assets")
    if not all(_has_table(conn, t) for t in needed):
        return 0
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    written = 0
    try:
        for (org,) in conn.execute(sa.text("SELECT id FROM organizations ORDER BY id")).all():
            written += (
                conn.execute(sa.text(_INSERT), {"org": org, "device_sources": list(_DEVICE_USER_SOURCES)}).rowcount or 0
            )
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    return written


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _TABLE):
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
            sa.Column("subject_kind", sa.String(20), nullable=False),
            sa.Column("subject_key", sa.String(64), nullable=False),
            sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("owner_group_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("origin", sa.String(20), nullable=False, server_default="person"),
            sa.Column("suggested_by", sa.String(80), nullable=False, server_default=""),
            sa.Column("unresolved", sa.String(200), nullable=False, server_default=""),
            sa.Column("set_by", sa.String(120), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.UniqueConstraint(
                "organization_id", "subject_kind", "subject_key", name="uq_organization_asset_owners_subject"
            ),
        )
        op.create_index("ix_organization_asset_owners_org_unresolved", _TABLE, ["organization_id", "unresolved"])
    # Commits the CREATE TABLE first: each organization's conversion is its own short transaction.
    with op.get_context().autocommit_block():
        convert_text_owners(op.get_bind())


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _TABLE):
        return
    set_lock_timeout(conn)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
