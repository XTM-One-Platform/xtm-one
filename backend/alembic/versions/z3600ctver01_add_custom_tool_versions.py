"""add custom_tool_versions: the version history of custom tools

Purely additive: one new table, so old replicas during a rolling deploy ignore
it. Nothing is backfilled: a tool without history gets its current state
recorded as "Initial version" just before its next change
(``services.custom_tool_versioning``).

Lock profile: the foreign keys to ``custom_tools`` and ``users`` take a SHARE
ROW EXCLUSIVE lock on both (DROP TABLE an ACCESS EXCLUSIVE one), so the DDL
runs under the ``lock_timeout`` belt. No ``terminate_lock_holders``: that lock
does not conflict with readers, which the pre-flight would kill.

Revision ID: z3600ctver01
Revises: z3528ctemlive1
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

# revision identifiers, used by Alembic.
revision: str = "z3600ctver01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3528ctemlive1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "custom_tool_versions"
_AUTHOR_INDEX = "ix_custom_tool_versions_author_id"


def _exists(conn: sa.engine.Connection, relation: str) -> bool:
    return conn.execute(sa.text("SELECT to_regclass(:name)"), {"name": relation}).scalar() is not None


def upgrade() -> None:
    conn = op.get_bind()
    # Fresh installs run create_all + stamp head; a re-run or a table created
    # by the startup create_all is a no-op.
    if _exists(conn, _TABLE) and _exists(conn, _AUTHOR_INDEX):
        return
    set_lock_timeout(conn)
    if not _exists(conn, _TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "tool_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("custom_tools.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("version_number", sa.Integer(), nullable=False),
            sa.Column("description", sa.Text(), nullable=False),
            sa.Column("input_schema", postgresql.JSON(), nullable=True),
            sa.Column("js_function", sa.Text(), nullable=True),
            sa.Column("language", sa.String(20), nullable=False),
            sa.Column("timeout", sa.Integer(), nullable=False),
            sa.Column("test_cases", postgresql.JSON(), nullable=True),
            sa.Column("test_code", sa.Text(), nullable=True),
            sa.Column(
                "author_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("commit_message", sa.Text(), nullable=True),
            sa.Column("is_locked", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("tool_id", "version_number", name="uq_custom_tool_versions_tool_ver"),
            sa.CheckConstraint("version_number > 0", name="ck_custom_tool_versions_version_positive"),
        )
    op.execute(f"CREATE INDEX IF NOT EXISTS {_AUTHOR_INDEX} ON {_TABLE} (author_id)")


def downgrade() -> None:
    conn = op.get_bind()
    if not _exists(conn, _TABLE):
        return
    set_lock_timeout(conn)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
