"""a2a_delegations: the work item a cut consult's partner task was handed to (#6768)

A consulted turn has neither a run nor a conversation on its delegations, so when a rollout cut it no
later run could collect the task. The durable ask written at the cut is now recorded on the row, and
the run dispatched for that ask may collect it.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - probed first, ``ADD COLUMN IF NOT EXISTS``.
* Lock-safe - a nullable column with no default is metadata-only; the ALTER runs under
  ``terminate_lock_holders`` and the lock_timeout belt. No foreign key and no index.
* Reversible - the downgrade drops the column.
* No row is written: an existing row was never handed over.

Revision ID: a6768consult1
Revises: a6728waiting1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import column_exists, set_lock_timeout, terminate_lock_holders

revision: str = "a6768consult1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "a6728waiting1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "a2a_delegations"
_COLUMN = "work_item_ref"


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE) or column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} UUID"))


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE) or not column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}"))
