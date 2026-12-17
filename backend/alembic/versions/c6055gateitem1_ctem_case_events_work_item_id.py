"""ctem_case_events: the decision item a gate event was waited or answered for (#6055)

A case may carry several gates of one key (three re-test gates
``ctem.validation.non_readonly``, a gate refiled after a question change). Gate
events named the key only, so once the first answer of the key was written, the
answers of the other gates matched "already answered" and were never written.

* ``ctem_case_events.work_item_id``: nullable ``VARCHAR(36)``, no default, no
  backfill (older events keep the key-only matching).

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - probed first, ``ADD COLUMN IF NOT EXISTS``.
* Lock-light and lock-safe - a nullable column with no default is a catalogue-only
  change; ``terminate_lock_holders`` and ``set_lock_timeout`` before the DDL.
* Reversible - the downgrade drops the column under the same belt.

Revision ID: c6055gateitem1
Revises: s6010retryidx1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "c6055gateitem1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "s6010retryidx1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_case_events"
_COLUMN = "work_item_id"


def _columns(conn: sa.engine.Connection) -> set[str] | None:
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return None
    return {c["name"] for c in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    columns = _columns(conn)
    if columns is None or _COLUMN in columns:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} VARCHAR(36)")


def downgrade() -> None:
    conn = op.get_bind()
    columns = _columns(conn)
    if columns is None or _COLUMN not in columns:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
