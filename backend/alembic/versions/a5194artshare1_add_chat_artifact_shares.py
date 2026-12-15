"""chat artifacts can be shared, apart from their conversation (#5194, slice 8)

Adds ``chat_artifact_shares`` (``models/chat_artifact_share.py``): one row per
shared chat artifact, keyed by its conversation and its name (every version of
it), carrying the three-tier visibility column set (``VisibilityColumns``) and
a b-tree on ``is_company_managed``, as every shareable work has it. Nothing is
shared before a person shares it: the table starts empty, no backfill.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - ``CREATE TABLE IF NOT EXISTS``, guarded foreign keys, indexes
  built only when missing. Fresh installs run ``create_all`` + ``stamp head``.
* Lock-safe - the table is created without inline foreign keys; they are added
  ``NOT VALID`` on the empty table (``terminate_lock_holders`` +
  ``set_lock_timeout``, rule 5) and validated separately. Indexes are plain
  builds (``create_index_in_place``) on an empty table.

Revision ID: a5194artshare1
Revises: e5204findasset1
Create Date: 2026-12-12 17:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (create_index_in_place, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "a5194artshare1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "e5204findasset1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "chat_artifact_shares"

_CREATE = """
CREATE TABLE IF NOT EXISTS chat_artifact_shares (
    id UUID PRIMARY KEY,
    user_id UUID,
    conversation_id UUID NOT NULL,
    filename VARCHAR(512) NOT NULL,
    is_company_managed BOOLEAN NOT NULL DEFAULT FALSE,
    shared_group_ids JSON,
    shared_group_permissions JSON,
    shared_user_ids JSON,
    shared_user_permissions JSON,
    access_restricted BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP WITH TIME ZONE,
    updated_at TIMESTAMP WITH TIME ZONE,
    CONSTRAINT uq_chat_artifact_shares_artifact UNIQUE (conversation_id, filename)
)
"""

# (constraint name, literal DDL): spelled out, never assembled from variables (S608).
_FOREIGN_KEYS: tuple[tuple[str, str], ...] = (
    (
        "chat_artifact_shares_conversation_id_fkey",
        "ALTER TABLE chat_artifact_shares ADD CONSTRAINT chat_artifact_shares_conversation_id_fkey "
        "FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE NOT VALID",
    ),
    (
        "chat_artifact_shares_user_id_fkey",
        "ALTER TABLE chat_artifact_shares ADD CONSTRAINT chat_artifact_shares_user_id_fkey "
        "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL NOT VALID",
    ),
)

_INDEXES: tuple[tuple[str, str], ...] = (
    ("ix_chat_artifact_shares_is_company_managed", "(is_company_managed)"),
    ("ix_chat_artifact_shares_user_id", "(user_id)"),
)


def _table_exists(conn, table: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :table"
            ),
            {"table": table},
        ).scalar()
    )


def _index_exists(conn, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = :name"),
            {"name": name},
        ).scalar()
    )


def _constraint_exists(conn, name: str) -> bool:
    return bool(conn.execute(sa.text("SELECT 1 FROM pg_constraint WHERE conname = :name"), {"name": name}).scalar())


def upgrade() -> None:
    conn = op.get_bind()
    if not _table_exists(conn, _TABLE):
        set_lock_timeout(conn)
        conn.execute(sa.text(_CREATE))
    for name, ddl in _FOREIGN_KEYS:
        if not _constraint_exists(conn, name):
            terminate_lock_holders(conn, _TABLE)
            set_lock_timeout(conn)
            conn.execute(sa.text(ddl))
        set_lock_timeout(conn)
        conn.execute(sa.text(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {name}"))

    with op.get_context().autocommit_block():
        for name, columns in _INDEXES:
            if not _index_exists(conn, name):
                create_index_in_place(conn, name, _TABLE, columns)


def downgrade() -> None:
    conn = op.get_bind()
    if not _table_exists(conn, _TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    conn.execute(sa.text(f"DROP TABLE IF EXISTS {_TABLE}"))
