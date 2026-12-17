"""ctem_signals: the index of the lookup retry's selection (#6010)

The lookup retry selects the ``to_validate`` signals whose decision failed a
read, oldest ``updated_at`` first, with a LIMIT. No index served the order: each
run read and sorted every ``to_validate`` row with its decision JSON, 3.8 to
6.4 s on ctem.one whatever the LIMIT (50 rows as long as 100), seconds taken
from the run's read window.

* ``ix_ctem_signals_state_updated``: ``(state, updated_at)``.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an
  INVALID residue dropped first).
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock
  ends with the build; the table holds tens of thousands of rows, a build of a
  second or so. A failed build is left to the model index reconciliation (the
  index is declared on the model).
* Reversible - the downgrade drops the index under the lock_timeout belt.

Revision ID: s6010retryidx1
Revises: f5951desc01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "s6010retryidx1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "f5951desc01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NAME = "ix_ctem_signals_state_updated"
_DEFINITION = "(state, updated_at)"


def _has_table(conn: sa.engine.Connection) -> bool:
    return sa.inspect(conn).has_table(_TABLE)


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        # Fresh install: create_all builds the table with the indexes the model declares.
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _NAME, _TABLE, _DEFINITION)


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_NAME}"))
