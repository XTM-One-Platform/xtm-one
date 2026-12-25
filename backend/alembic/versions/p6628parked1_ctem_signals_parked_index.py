"""ctem_signals: the parked recheck's index (#6628)

The recheck of the parked signals after a profile change selected them on ``updated_at``,
which every attempt moves: a row cut or left undecided dropped out until the next save. It
now selects on the profile copy the row's decision was taken on (``decision.profile_read_at``,
else ``decided_at``), oldest attempt first, and counts what is owed.

* ``ix_ctem_signals_parked``: ``(organization_id, coalesce(gate_attempted_at, updated_at),
  <the proof, COLLATE "C">)``, those rows only.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an
  INVALID residue dropped first).
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock
  ends with the build. A failed build is left to the model index reconciliation
  (the index is declared on the model). The downgrade's drop runs under the lock_timeout belt.
* Reversible - the downgrade drops the index.
* No row is written.

Revision ID: p6628parked1
Revises: h6606mahold01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "p6628parked1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "h6606mahold01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NAME = "ix_ctem_signals_parked"
_DEFINITION = (
    "(organization_id, coalesce(gate_attempted_at, updated_at),"
    " (coalesce(decision ->> 'profile_read_at', decision ->> 'decided_at', '') COLLATE \"C\"))"
    " WHERE ((state = 'to_validate' OR (state = 'discarded'"
    " AND (decision ->> 'reason_code') IN ('version_not_affected', 'asset_not_seen')))"
    " AND (evidence ->> 'rolled_back') IS NULL)"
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
