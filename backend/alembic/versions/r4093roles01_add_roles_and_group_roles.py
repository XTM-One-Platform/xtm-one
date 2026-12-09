"""add roles and group_roles: coarse capabilities carried by groups (#4093)

Purely additive: two new tables and the two built-in roles, no change to any
existing column, so old replicas during a rolling deploy ignore tables they
do not know about. Every existing non-administrator resolves to the built-in
``Default`` role (the platform default), which carries exactly what a
non-administrator could do before, so nothing changes until an administrator
assigns a narrower role or changes the platform default.

Revision ID: r4093roles01
Revises: t4090trvis01
Create Date: 2026-12-06 22:00:00.000000
"""

import json
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "r4093roles01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "t4090trvis01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Frozen copies of ``services/capabilities.py`` at this revision: a migration
#: never imports the moving constant.
_ALL = [
    "agents.create",
    "fleets.create",
    "automations.create",
    "integrations.create",
    "knowledge.create",
    "sharing.groups",
    "chat.use",
    "api.keys",
]
_BUILTINS = (
    ("administrator", "Administrator", "Every capability. Administrators hold it whatever their groups.", False),
    ("default", "Default", "What every person could do before roles existed.", True),
)

_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_group_roles_group_id", "group_roles", ["group_id"]),
    ("ix_group_roles_role_id", "group_roles", ["role_id"]),
)


def _has_table(conn, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n"
            ),
            {"n": name},
        ).scalar()
    )


def _has_index(conn, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = :n"),
            {"n": name},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()

    # Fresh installs run create_all + stamp head (this body never executes; the
    # boot seed ``capabilities.seed_builtin_roles`` writes the two rows) and the
    # migrations CI job re-runs it on an upgraded database: every object is
    # probed on its own so both, and a partial state, converge.
    if not _has_table(conn, "roles"):
        op.create_table(
            "roles",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("name", sa.String(100), nullable=False, unique=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("capabilities", postgresql.JSON(), nullable=False),
            sa.Column("builtin_key", sa.String(40), nullable=True, unique=True),
            sa.Column("platform_default", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True, server_default=sa.text("now()")),
            if_not_exists=True,
        )
    if not _has_index(conn, "uq_roles_platform_default"):
        op.create_index(
            "uq_roles_platform_default",
            "roles",
            ["platform_default"],
            unique=True,
            postgresql_where=sa.text("platform_default"),
            if_not_exists=True,
        )

    # Its foreign keys install triggers on `groups` (SHARE ROW EXCLUSIVE there):
    # the belt makes a contended attempt fail fast (55P03, retried by the
    # startup runner) instead of queueing the groups' writers behind it.
    if not _has_table(conn, "group_roles"):
        set_lock_timeout(conn)
        op.create_table(
            "group_roles",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "group_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("groups.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "role_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("roles.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True, server_default=sa.text("now()")),
            sa.UniqueConstraint("group_id", "role_id", name="uq_group_roles_group_role"),
            if_not_exists=True,
        )

    missing = [(name, table, cols) for name, table, cols in _INDEXES if not _has_index(conn, name)]
    if missing:
        set_lock_timeout(conn)
        for name, table, cols in missing:
            op.create_index(name, table, cols, if_not_exists=True)

    # The built-in roles. A name already taken (never on an upgrade: the table
    # is new) is left alone, as the boot seed does.
    for key, name, description, is_default in _BUILTINS:
        conn.execute(
            sa.text(
                "INSERT INTO roles (id, name, description, capabilities, builtin_key, platform_default, "
                "created_at, updated_at) "
                "VALUES (:id, :name, :description, CAST(:caps AS json), :key, :is_default, now(), now()) "
                "ON CONFLICT DO NOTHING"
            ),
            {
                "id": uuid.uuid4(),
                "name": name,
                "description": description,
                "caps": json.dumps(_ALL),
                "key": key,
                "is_default": is_default,
            },
        )


def downgrade() -> None:
    conn = op.get_bind()
    if _has_table(conn, "group_roles"):
        set_lock_timeout(conn)
        op.drop_table("group_roles", if_exists=True)
    if _has_table(conn, "roles"):
        op.drop_table("roles", if_exists=True)
