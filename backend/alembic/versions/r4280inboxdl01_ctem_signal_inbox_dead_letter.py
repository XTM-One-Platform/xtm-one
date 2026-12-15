"""ctem_signal_inbox: claim lease, dead-letter columns and the claim index (#4280)

The signal inbox deleted a delivery after 10 timeouts or 5 failures, and its claim
added one attempt to every row of a 200-row batch up front, so a pod killed
mid-batch moved rows toward that delete without a recording. OpenCTI never resends a
webhook: a deleted delivery was lost.

Three nullable columns, no rewrite of the table (ADD COLUMN without a default is a
catalog change): ``claimed_until`` (the lease of the drain that claimed the row),
``dead_lettered_at`` and ``last_error`` (a row past the caps is kept out of the
claim, replayable), and ``object_key`` (the key repeated updates of one OpenCTI object
share, set at accept). Then the partial index the claim reads, ``(attempts,
created_at) WHERE dead_lettered_at IS NULL``: on a table of 1M+ rows the claim
sorted the whole table; and ``(object_key, created_at) WHERE object_key IS NOT NULL
AND dead_lettered_at IS NULL``, which folds the earlier updates of an object across
the backlog (empty at the upgrade: older rows have none). Both built in place
(``create_index_in_place``, performance indexes: bounded, and
built by ``_ensure_model_indexes`` after the upgrade if the build times out), never
``CONCURRENTLY``, which hung a rollout under the migration lock.

Revision ID: r4280inboxdl01
Revises: r4179decans01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, create_index_in_place,
                                    set_lock_timeout, terminate_lock_holders)

revision: str = "r4280inboxdl01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r4179decans01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signal_inbox"
_INDEX = "ix_ctem_signal_inbox_claim"
_OBJECT_INDEX = "ix_ctem_signal_inbox_object_key"
_COLUMNS = (
    ("claimed_until", sa.DateTime(timezone=True)),
    ("dead_lettered_at", sa.DateTime(timezone=True)),
    ("last_error", sa.String(500)),
    ("object_key", sa.String(400)),
)


def _has_table(conn, table: str) -> bool:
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
    if not _has_table(conn, _TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name, kind in _COLUMNS:
        if not column_exists(conn, _TABLE, name):
            op.add_column(_TABLE, sa.Column(name, kind, nullable=True))
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, _TABLE, "(attempts, created_at) WHERE dead_lettered_at IS NULL")
        create_index_in_place(
            conn,
            _OBJECT_INDEX,
            _TABLE,
            "(object_key, created_at) WHERE object_key IS NOT NULL AND dead_lettered_at IS NULL",
        )


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"DROP INDEX IF EXISTS {_OBJECT_INDEX}")
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
    for name, _kind in reversed(_COLUMNS):
        if column_exists(conn, _TABLE, name):
            op.drop_column(_TABLE, name)
