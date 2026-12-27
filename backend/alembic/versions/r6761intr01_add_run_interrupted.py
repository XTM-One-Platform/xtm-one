"""keep on a run and a delegation that the platform ended it (#6761)

``assignment_runs.interrupted`` and ``agent_delegations.interrupted`` say the platform ended the work
itself (a rollout, a restart, a worker lost, a caller gone first), which used to be read back from the
words of ``error`` at every read. New rows get it with their error, from the kind the error carries.

The data step marks the failed rows written before this revision, by the four texts the platform wrote
at this revision (``_TEXTS``, frozen here), so no past run changes verdict. Rows are marked ``_BATCH``
at a time in an ``autocommit_block``, each batch committed on its own under the session
``lock_timeout``; a re-run finds no row left to mark.

Lock profile: one metadata-only ``ADD COLUMN ... DEFAULT false`` per table (no rewrite).

Revision ID: r6761intr01
Revises: m6723missing1
Create Date: 2026-12-27 12:50:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT, set_lock_timeout, terminate_lock_holders

revision: str = "r6761intr01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "m6723missing1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("assignment_runs", "agent_delegations")
_COLUMN = "interrupted"
_BATCH = 5000
#: What the platform wrote on a run it ended, as of this revision.
_TEXTS = (
    "%cut by a rollout%",
    "%Consult cancelled before the consulted agent answered%",
    "%Run marked as failed by stale-assignment-run cleanup.%",
    "%its worker was lost%",
)


def _present(conn: sa.Connection, table: str) -> bool | None:
    """Whether the column is there; ``None`` when the table is not (a fresh install builds it whole)."""
    inspector = sa.inspect(conn)
    if not inspector.has_table(table):
        return None
    return _COLUMN in {c["name"] for c in inspector.get_columns(table)}


def mark_interrupted_rows(conn: sa.Connection, table: str, batch_size: int = _BATCH) -> int:
    """Mark the failed rows of *table* the platform ended; the number marked.

    Meant for an autocommit connection: every statement is its own transaction, so ``lock_timeout``
    is set for the session and put back afterwards.
    """
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    marked = 0
    try:
        while True:
            count = conn.execute(
                sa.text(
                    f"UPDATE {table} SET interrupted = true WHERE id IN ("  # noqa: S608
                    f"SELECT id FROM {table} WHERE status = 'failed' AND NOT interrupted "
                    "AND error LIKE ANY(CAST(:texts AS text[])) LIMIT CAST(:batch AS integer))"
                ),
                {"texts": list(_TEXTS), "batch": batch_size},
            ).rowcount
            if not count:
                return marked
            marked += count
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def upgrade() -> None:
    conn = op.get_bind()
    tables = [table for table in _TABLES if _present(conn, table) is not None]
    for table in tables:
        if _present(conn, table):
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {_COLUMN} BOOLEAN NOT NULL DEFAULT false")
    # Commits the columns first: the marking never runs under the tables' locks. A run of this
    # revision cut in the middle finds the columns there and marks what is left.
    with op.get_context().autocommit_block():
        for table in tables:
            mark_interrupted_rows(op.get_bind(), table)


def downgrade() -> None:
    conn = op.get_bind()
    for table in _TABLES:
        if not _present(conn, table):
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {_COLUMN}")
