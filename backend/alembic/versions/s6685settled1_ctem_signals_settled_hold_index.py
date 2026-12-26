"""ctem_signals: the index of the settled holds to read again (#6685)

A signal held ``settled_not_relevant`` before #6685 may name devices its closed case never
covered. A pass reads each of these holds again once, oldest attempt first.

* ``ix_ctem_signals_settled_hold``: ``(coalesce(gate_attempted_at, updated_at))``, those rows
  only. Every hold written since names its rule, so the index only empties.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an
  INVALID residue dropped first).
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock
  ends with the build. It reads the table once, and the decision of its watchlist rows.
  A failed build is left to the model index reconciliation (the index is declared on the
  model). The downgrade's drop runs under the lock_timeout belt.
* Reversible - the downgrade drops the index.
* No row is written.

Revision ID: s6685settled1
Revises: s6666selfitem1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "s6685settled1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "s6666selfitem1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NAME = "ix_ctem_signals_settled_hold"
_DEFINITION = (
    "(coalesce(gate_attempted_at, updated_at))"
    " WHERE (state = 'watchlist' AND (decision ->> 'reason_code') = 'settled_not_relevant'"
    " AND (decision ->> 'hold_rule') IS NULL)"
)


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
