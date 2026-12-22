"""ctem_signals: the score recheck's index on the recheck clock, with the rows marked due (#6539)

The score recheck selected the ``score_missing`` holds on ``updated_at``, which every
re-sighting moves: a signal seen more than once a day never aged into it. It now
selects on ``coalesce(gate_attempted_at, updated_at)``, and also takes the signals that
kept a scored verdict through a sighting and are due for a score read
(``decision.scores_due_since``).

* ``ix_ctem_signals_score_recheck``: the clock, those rows only. It replaces
  ``ix_ctem_signals_score_missing`` (``updated_at``, the ``score_missing`` rows).

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an
  INVALID residue dropped first); the old index is dropped ``IF EXISTS``.
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock
  ends with the build. A failed build is left to the model index reconciliation
  (the index is declared on the model). The drop runs under the lock_timeout belt.
* Reversible - the downgrade builds the old index and drops the new one.
* No row is written.

Revision ID: s6539scorei1
Revises: e6303extidx01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "s6539scorei1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "e6303extidx01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NEW = "ix_ctem_signals_score_recheck"
_NEW_DEFINITION = (
    "(coalesce(gate_attempted_at, updated_at))"
    " WHERE ((state = 'watchlist' AND (decision ->> 'reason_code') = 'score_missing')"
    " OR (state <> 'case_opened' AND (decision ->> 'scores_due_since') IS NOT NULL))"
)
_OLD = "ix_ctem_signals_score_missing"
_OLD_DEFINITION = "(updated_at) WHERE state = 'watchlist' AND (decision ->> 'reason_code') = 'score_missing'"


def _has_table(conn: sa.engine.Connection) -> bool:
    return sa.inspect(conn).has_table(_TABLE)


def _replace(built: str, definition: str, dropped: str) -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        # Fresh install: create_all builds the table with the indexes the model declares.
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, built, _TABLE, definition)
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"DROP INDEX IF EXISTS {dropped}"))


def upgrade() -> None:
    _replace(_NEW, _NEW_DEFINITION, _OLD)


def downgrade() -> None:
    _replace(_OLD, _OLD_DEFINITION, _NEW)
