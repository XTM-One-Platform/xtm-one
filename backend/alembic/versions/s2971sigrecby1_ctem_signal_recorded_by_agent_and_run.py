"""ctem_signals: the agent and the run that recorded a signal (#2971)

A signal kept only the user it was recorded for (``recorded_by``): a stray
signal an agent wrote under a free-text provider could not be traced back to
the agent or the run. Two nullable columns, ``recorded_by_agent_id`` and
``recorded_by_run_id``, hold them; a listener or an API call leaves them null.
No backfill: the rows written before this revision never stored either.

``ctem_signals`` is hot (every listener writes it), so the lock-safe recipe
applies: idempotency probe and early return, ``terminate_lock_holders``,
``set_lock_timeout``, guarded DDL. A nullable column with no default is a
metadata-only change.

Revision ID: s2971sigrecby1
Revises: s2938ssmanaged1
Create Date: 2026-11-29 07:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "s2971sigrecby1"
down_revision: str | Sequence[str] | None = "s2938ssmanaged1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_COLUMNS = ("recorded_by_agent_id", "recorded_by_run_id")


def _has_table(conn: sa.engine.Connection) -> bool:
    return bool(sa.inspect(conn).has_table(_TABLE))


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    missing = [c for c in _COLUMNS if not column_exists(conn, _TABLE, c)]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for column in missing:
        conn.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {column} VARCHAR(64)"))


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    present = [c for c in _COLUMNS if column_exists(conn, _TABLE, c)]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for column in present:
        conn.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {column}"))
