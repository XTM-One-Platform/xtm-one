"""ctem_signals: the indexes of the Signals list (#3158)

The Signals page reads one page at a time, newest sighting first, filtered by
source and case: without an index on that order every page sorted the whole
table and an OFFSET skipped N rows of it.

* ``ix_ctem_signals_org_last_seen``: ``(organization_id, last_seen_at, id)``, the
  default order (``last_seen_at DESC, id DESC``) read by a backward scan.
* ``ix_ctem_signals_org_first_seen``: ``(organization_id, first_seen_at, id)``, the
  First seen sort.
* ``ix_ctem_signals_org_source``: ``(organization_id, source_provider)``, the Source
  filter and its facet counts.
* ``ix_ctem_signals_org_case``: ``(organization_id, case_id)``, a case's signals.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - each index is built with ``create_index_in_place`` (``IF NOT
  EXISTS``, an INVALID residue dropped first).
* Lock-safe - each build runs in its own ``autocommit_block``, so its SHARE lock
  ends with the build; the table holds thousands of rows, a build of a second
  or less. A failed build is left to the model index reconciliation (the four
  indexes are declared on the model).
* Reversible - the downgrade drops the four indexes under the lock_timeout belt.

Revision ID: u3158sigidx1
Revises: t3020mediafb1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (create_index_in_place, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "u3158sigidx1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "t3020mediafb1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_INDEXES: tuple[tuple[str, str], ...] = (
    ("ix_ctem_signals_org_last_seen", "(organization_id, last_seen_at, id)"),
    ("ix_ctem_signals_org_first_seen", "(organization_id, first_seen_at, id)"),
    ("ix_ctem_signals_org_source", "(organization_id, source_provider)"),
    ("ix_ctem_signals_org_case", "(organization_id, case_id)"),
)


def _has_table(conn: sa.engine.Connection) -> bool:
    return sa.inspect(conn).has_table(_TABLE)


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        # Fresh install: create_all builds the table with the indexes the model declares.
        return
    for name, definition in _INDEXES:
        with op.get_context().autocommit_block():
            create_index_in_place(conn, name, _TABLE, definition)


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name, _definition in _INDEXES:
        op.execute(sa.text(f"DROP INDEX IF EXISTS {name}"))
