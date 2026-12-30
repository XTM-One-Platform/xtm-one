"""add the runner command receipts

A command written to a WebSocket whose peer is gone looks delivered. What the
transport needs to send it again, once and only when it never arrived
(``runner_transport.claim_next_command``):

* ``runners.connection_id``: the connection the runner last spoke on, the only
  one handed commands, whichever replica serves it;
* ``runner_commands.delivered_to`` / ``delivered_over``: the runner process and
  the connection a command was last sent to;
* ``runner_commands.received_at``: when the machine confirmed it.

All nullable with no default: an existing row reads as sent to a runner that
sends no receipts, which is what it was.

Lock profile: nullable ``ADD COLUMN`` without a default is metadata-only on
PG 11+, but takes ACCESS EXCLUSIVE on two tables the runner transport reads and
writes on every heartbeat and poll. Canonical pre-flight, one table at a time:
idempotency probe -> terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Plus one partial index for the scheduler's sweep of the confirmed commands past
their lease, built by ``create_index_in_place`` in an autocommit block (no row
matches it yet, so the build is one scan of the table).

Revision ID: m7335receipt01
Revises: a7330notcheck1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import (
    create_index_in_place,
    set_lock_timeout,
    terminate_lock_holders,
)

# revision identifiers, used by Alembic.
revision: str = "m7335receipt01"
down_revision: str | None = "a7330notcheck1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = {
    "runners": {"connection_id": "VARCHAR(36)"},
    "runner_commands": {
        "delivered_to": "VARCHAR(64)",
        "delivered_over": "VARCHAR(36)",
        "received_at": "TIMESTAMP WITH TIME ZONE",
    },
}
_INDEX = "ix_runner_commands_received_dispatched"


def _existing_columns(conn: sa.Connection, table: str) -> set[str]:
    # Scoped to the active schema: information_schema.columns spans them all.
    rows = conn.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table"
        ),
        {"table": table},
    )
    return {row[0] for row in rows}


def upgrade() -> None:
    conn = op.get_bind()
    for table, columns in _COLUMNS.items():
        # Idempotency probe - steady-state re-runs take NO lock.
        missing = {name: kind for name, kind in columns.items() if name not in _existing_columns(conn, table)}
        if not missing:
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        added = ", ".join(f"ADD COLUMN IF NOT EXISTS {name} {kind}" for name, kind in missing.items())
        op.execute(f"ALTER TABLE {table} {added}")
    with op.get_context().autocommit_block():
        create_index_in_place(
            conn,
            _INDEX,
            "runner_commands",
            "(dispatched_at) WHERE status = 'dispatched' AND received_at IS NOT NULL",
        )


def downgrade() -> None:
    conn = op.get_bind()
    # Dropping received_at drops the index over it.
    for table, columns in reversed(_COLUMNS.items()):
        present = [name for name in columns if name in _existing_columns(conn, table)]
        if not present:
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {table} " + ", ".join(f"DROP COLUMN IF EXISTS {name}" for name in present))
