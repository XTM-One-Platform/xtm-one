"""ctem_signals: the index of the code findings held before their advisory was compared (#7583)

A closed case keyed on a package held every later finding on that package, whatever its advisory. The
settled recheck reads those holds again once, to send back the ones whose advisory no close covered.

* ``ix_ctem_signals_flaw_hold``: ``(coalesce(gate_attempted_at, updated_at))``, those rows only.
  Every hold of a code finding written since names its rule, so the index only empties.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an INVALID residue
  dropped first); the drop is ``IF EXISTS``.
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock ends with the
  build. It reads the table once, and the decision of its watchlist code findings. A failed build
  is left to the model index reconciliation (the index is declared on the model).
* Reversible - the downgrade drops the index.
* No row is written.

Revision ID: f7583flawhold1
Revises: a7507runas1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "f7583flawhold1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "a7507runas1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NAME = "ix_ctem_signals_flaw_hold"
_DEFINITION = (
    "(coalesce(gate_attempted_at, updated_at))"
    " WHERE (state = 'watchlist' AND subject_kind = 'code' AND (decision ->> 'reason_code')"
    " IN ('settled_not_relevant', 'not_relevant_same_devices', 'decided_no_new_fact')"
    " AND (decision ->> 'hold_rule') IS DISTINCT FROM 'flaws')"
)


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        # Fresh install: create_all builds the table with the indexes the model declares.
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _NAME, _TABLE, _DEFINITION)


def downgrade() -> None:
    conn = op.get_bind()
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_NAME}"))
