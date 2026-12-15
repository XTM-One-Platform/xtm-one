"""A2A per-exposure credentials removed, no legacy (#5257)

#5257 (release 1212, no legacy): the A2A partner credential minted per
exposure by the old explicit toggle (``mcp_oauth_clients.a2a_exposure_id``) is
no longer a credential: only an ``oauth_a2a`` integration's credential
(``a2a_integration_id``) mints a partner token, and a federated caller never
borrows an exposure's registration. This migration deletes the per-exposure
registrations, then drops the column and its index.

The delete runs in batches of ``BATCH`` in an ``autocommit_block`` (each
statement commits on its own, backend/AGENTS.md rule 4) under the session
``lock_timeout``. The column drop takes ACCESS EXCLUSIVE on a live table, so it
follows the canonical recipe: same-role lock holders terminated, then a bounded
lock wait. Idempotent: a database without the column is left as it is.

Downgrade puts the nullable column and its index back; the deleted
registrations are not restored (a partner re-registers through its
``oauth_a2a`` integration).

Revision ID: v5257a2aexp01
Revises: u5257bltnids01
Create Date: 2026-12-14 03:40:00.000000
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (DEFAULT_LOCK_TIMEOUT, set_lock_timeout,
                                    terminate_lock_holders)
from sqlalchemy.dialects import postgresql

revision: str = "v5257a2aexp01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5257bltnids01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_TABLE = "mcp_oauth_clients"
_COLUMN = "a2a_exposure_id"
_INDEX = "ix_mcp_oauth_clients_a2a_exposure_id"

#: Rows one batch deletes, each batch committed on its own (rule 4).
BATCH = 5000

_DELETE = sa.text(
    """
    DELETE FROM mcp_oauth_clients
     WHERE id IN (SELECT id FROM mcp_oauth_clients WHERE a2a_exposure_id IS NOT NULL LIMIT :batch)
    """
)


def _has_column(conn) -> bool:
    return any(c["name"] == _COLUMN for c in sa.inspect(conn).get_columns(_TABLE))


def upgrade() -> None:
    deleted = 0
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        if not sa.inspect(conn).has_table(_TABLE) or not _has_column(conn):
            return
        previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
        try:
            while True:
                count = conn.execute(_DELETE, {"batch": BATCH}).rowcount or 0
                deleted += count
                if count < BATCH:
                    break
        finally:
            conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    logger.info("#5257: %d per-exposure A2A registration(s) deleted", deleted)

    conn = op.get_bind()
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
    op.drop_column(_TABLE, _COLUMN)


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE) or _has_column(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.add_column(
        _TABLE,
        sa.Column(
            _COLUMN,
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("a2a_exposures.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index(_INDEX, _TABLE, [_COLUMN])
