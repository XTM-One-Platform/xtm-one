"""a2a_delegations: when a turn with no conversation ended, and what it read (#6786)

A turn with no conversation (a consult, a background task, an external agent's task) that ended while
a partner still worked dropped the answer: nothing said the turn was over, so no event was raised, and
no later run of the agent was allowed to collect the task. ``turn_ended_at`` says it, and
``answer_read_at`` that the turn had read the answer itself, so no event is raised for that one.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - probed first, ``ADD COLUMN IF NOT EXISTS``.
* Lock-safe - nullable columns with no default are metadata-only; the ALTER runs under
  ``terminate_lock_holders`` and the lock_timeout belt. No foreign key and no index.
* Reversible - the downgrade drops the columns.
* No row is written: an existing row keeps the rule it was written under.

Revision ID: a6786turnend1
Revises: a6768consult1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import column_exists, set_lock_timeout, terminate_lock_holders

revision: str = "a6786turnend1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "a6768consult1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "a2a_delegations"
_COLUMNS = ("turn_ended_at", "answer_read_at")


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE) or all(column_exists(conn, _TABLE, c) for c in _COLUMNS):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    added = ", ".join(f"ADD COLUMN IF NOT EXISTS {c} TIMESTAMP WITH TIME ZONE" for c in _COLUMNS)
    op.execute(sa.text(f"ALTER TABLE {_TABLE} {added}"))


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE) or not any(column_exists(conn, _TABLE, c) for c in _COLUMNS):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    dropped = ", ".join(f"DROP COLUMN IF EXISTS {c}" for c in _COLUMNS)
    op.execute(sa.text(f"ALTER TABLE {_TABLE} {dropped}"))
