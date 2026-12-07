"""add model_catalog: the LiteLLM model map read from a GitHub file

The platform no longer ships a copy of LiteLLM's
``model_prices_and_context_window.json``: it reads the file from GitHub (the
URL an administrator sets in Settings > Usage and quotas > Model pricing) and
keeps what it reads in this one-row table (``app.llm.model_catalog``).

Purely additive: one new table, so old replicas during a rolling deploy ignore
it. Nothing is backfilled: the scheduler reads the file on its first tick.

Lock profile: a new table with no foreign key takes no lock on any existing
relation; DROP TABLE takes an ACCESS EXCLUSIVE lock on this one only. The DDL
still runs under the ``lock_timeout`` belt.

Revision ID: z3610mcat01
Revises: z3600ctver01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout

# revision identifiers, used by Alembic.
revision: str = "z3610mcat01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3600ctver01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "model_catalog"
_SINGLETON_INDEX = "ix_model_catalog_singleton"


def _exists(conn: sa.engine.Connection, relation: str) -> bool:
    return conn.execute(sa.text("SELECT to_regclass(:name)"), {"name": relation}).scalar() is not None


def upgrade() -> None:
    conn = op.get_bind()
    # Fresh installs run create_all + stamp head; a re-run or a table created
    # by the startup create_all is a no-op.
    if _exists(conn, _TABLE) and _exists(conn, _SINGLETON_INDEX):
        return
    set_lock_timeout(conn)
    if not _exists(conn, _TABLE):
        op.create_table(
            _TABLE,
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("source_url", sa.String(2048), nullable=True),
            sa.Column("fetched_from", sa.String(2048), nullable=True),
            sa.Column("content_sha256", sa.String(64), nullable=True),
            sa.Column("entries", postgresql.JSON(), nullable=True),
            sa.Column("model_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {_SINGLETON_INDEX} ON {_TABLE} ((true))")


def downgrade() -> None:
    conn = op.get_bind()
    if not _exists(conn, _TABLE):
        return
    set_lock_timeout(conn)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
