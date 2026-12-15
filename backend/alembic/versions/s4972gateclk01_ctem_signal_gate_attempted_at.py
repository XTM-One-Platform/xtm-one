"""ctem_signals: the clock of the new-signal recheck, apart from the sightings (#4972)

``recheck_new`` and ``count_new_backlog`` selected the ``new`` signals by
``updated_at``, which every re-sighting of the same dedupe key moves: a signal
seen again more often than the grace (10 minutes) never aged in and stayed
``new`` for as long as it kept being seen. ``gate_attempted_at`` is set at the
first sighting and moved only by a gate decision attempt (a decision, a deferred
row rotated, a row that failed); the recheck selects on
``coalesce(gate_attempted_at, updated_at)``.

No backfill: a row written before this revision keeps the column null and the
recheck reads its ``updated_at``, as before (backend/AGENTS.md rule 4, no
unbounded backfill on a hot table). Its next decision attempt sets the column.

``ctem_signals`` is hot (every listener writes it), so the lock-safe recipe
applies: idempotency probe and early return, ``terminate_lock_holders``,
``set_lock_timeout``, guarded DDL. A nullable column with no default is a
metadata-only change.

Revision ID: s4972gateclk01
Revises: h3597hubconn01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "s4972gateclk01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "h3597hubconn01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_COLUMN = "gate_attempted_at"


def _has_table(conn: sa.engine.Connection) -> bool:
    return bool(sa.inspect(conn).has_table(_TABLE))


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn) or column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    conn.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} TIMESTAMP WITH TIME ZONE"))


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn) or not column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    conn.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}"))
