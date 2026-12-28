"""index the references of workset_items that no index covered (#7006)

``workset_items.duplicate_of`` references ``workset_items.id`` with ``ON DELETE
SET NULL`` and had no index. Deleting a workset cascades to its items, and
PostgreSQL then looks for the rows pointing at each deleted item: one scan of
the whole table per item, across all worksets. On a busy install the delete of
one workset passed the 30 s ``statement_timeout``, so the hourly retention sweep
never purged anything. Deleting a file (``file_attachment_id``) or an agent
(``claimed_by_agent_id``) runs the same scan, once per deleted row.

The indexes are declared on the model, so a fresh install gets them from
``create_all`` and this body does not run there.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an
  INVALID residue dropped first).
* Lock-safe - each build commits on its own in an ``autocommit_block``. It holds
  a SHARE lock on ``workset_items``, which blocks writes to that table and not
  reads, for one read of the table, under the lock_timeout belt. A failed build
  does not stop startup: the boot-time model index reconciliation builds it.
* Reversible - the downgrade drops the indexes under the same belt.
* No row is written.

Revision ID: w7006refidx1
Revises: r6867listed1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "w7006refidx1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "r6867listed1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "workset_items"
_INDEXES = (
    ("ix_workset_items_duplicate_of", "(duplicate_of)"),
    ("ix_workset_items_file_attachment", "(file_attachment_id)"),
    ("ix_workset_items_claimed_by_agent", "(claimed_by_agent_id)"),
)


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    with op.get_context().autocommit_block():
        for name, definition in _INDEXES:
            create_index_in_place(conn, name, _TABLE, definition)


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name, _definition in _INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
