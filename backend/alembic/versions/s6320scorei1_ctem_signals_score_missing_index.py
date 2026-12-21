"""ctem_signals: the index of the score recheck's selection (#6320)

The score recheck selects the watchlist signals held ``score_missing``, oldest
``updated_at`` first, with a LIMIT. ``ix_ctem_signals_state_updated`` serves the
order, but the reason is in the decision JSON: the walk reads the decision of
every older watchlist row held for another reason, and those rows never move
(129,500 ``score_below_policy`` rows of 189,000 on ctem.one, 21 Dec 2026).

* ``ix_ctem_signals_score_missing``: ``(updated_at)``, the ``score_missing``
  watchlist rows only.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an
  INVALID residue dropped first).
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock
  ends with the build. A failed build is left to the model index reconciliation
  (the index is declared on the model).
* Reversible - the downgrade drops the index under the lock_timeout belt.

Revision ID: s6320scorei1
Revises: h3604hubmail01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "s6320scorei1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "h3604hubmail01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NAME = "ix_ctem_signals_score_missing"
_DEFINITION = "(updated_at) WHERE state = 'watchlist' AND (decision ->> 'reason_code') = 'score_missing'"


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
