"""add work_items.carries_private_work

``carries_private_work`` is set by the platform, never by an agent, when the
item is filed or updated from work that reads a person's private agent
memory (a conversation, a run or a flow run in a person's lane), and never
cleared: the inbox run, CI re-trigger and flow run the item starts then keep
a person's lane. A boolean with a constant default: ``ADD COLUMN`` is
metadata-only. The backfill marks the items filed from a conversation, the
origin the column can read without the run it names. It walks the primary
key in bounded batches (the next ``_BATCH_SIZE`` ids after the last batch's),
each committed on its own (``autocommit_block``), so the table is read once
and no transaction holds more than ``_BATCH_SIZE`` row locks;
``lock_timeout`` bounds each batch's wait. Idempotent: a marked item no
longer matches, so an interrupted run resumes and a re-run is a no-op. Fresh installs run ``create_all`` +
``stamp head``: the body never executes there and nothing is to backfill.

Revision ID: p2607prvwrk01
Revises: r4093roles01
Create Date: 2026-12-03 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT, set_lock_timeout, terminate_lock_holders

revision: str = "p2607prvwrk01"
# NOT a constant: must always be the base branch's CURRENT head, re-pointed
# whenever it gains a migration (backend/AGENTS.md > "Database migrations
# (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r4093roles01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "work_items"
_COLUMN = "carries_private_work"
_BATCH_SIZE = 500


def _column_exists(conn) -> bool:
    # Scoped to the active schema: information_schema spans every schema.
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :table AND column_name = :column"
            ),
            {"table": _TABLE, "column": _COLUMN},
        ).scalar()
    )


def backfill_in_batches(conn, batch_size: int = _BATCH_SIZE) -> int:
    """Mark the items filed from a conversation *batch_size* at a time;
    returns how many.

    Meant for an autocommit connection: ``lock_timeout`` is set for the
    session and put back afterwards (``SET LOCAL`` would not outlive the
    statement).
    """
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    total = 0
    after = None
    try:
        while True:
            # The last id of the next batch, read on the primary key alone.
            upper = conn.execute(
                sa.text(
                    "SELECT id FROM (SELECT id FROM work_items "
                    "WHERE (CAST(:after AS uuid) IS NULL OR id > CAST(:after AS uuid)) "
                    "ORDER BY id LIMIT :n) AS batch ORDER BY id DESC LIMIT 1"
                ),
                {"after": after, "n": batch_size},
            ).scalar()
            if upper is None:
                return total
            result = conn.execute(
                sa.text(
                    "UPDATE work_items SET carries_private_work = TRUE "
                    "WHERE (CAST(:after AS uuid) IS NULL OR id > CAST(:after AS uuid)) AND id <= :upper "
                    "AND conversation_id IS NOT NULL AND carries_private_work IS FALSE"
                ),
                {"after": after, "upper": upper},
            )
            total += result.rowcount
            after = upper
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def upgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} BOOLEAN NOT NULL DEFAULT false")
    # Outside the column check: a run interrupted mid-backfill resumes here.
    with op.get_context().autocommit_block():
        backfill_in_batches(op.get_bind())


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
