"""ctem_case_events: the index of the closed members whose devices are to be compared (#6728)

A later sighting could change the devices a signal of a closed case names. The ``covered_devices``
event keeps what the signal said at the close; the settled recheck now reads those not compared
yet, gives the signal its devices back and decides the new ones apart.

* ``ix_ctem_case_events_covered_waiting``: ``(case_id)``, those events only. Each is marked once
  read, so the index empties.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an INVALID residue
  dropped first); the drop is ``IF EXISTS``.
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock ends with the
  build, which reads the table once. A failed build is left to the model index reconciliation (the
  index is declared on the model). The drop runs under the lock_timeout belt.
* Reversible - the downgrade drops the index.
* No row is written.

Revision ID: a6728waiting1
Revises: a6703casehold1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "a6728waiting1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "a6703casehold1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_case_events"
_NAME = "ix_ctem_case_events_covered_waiting"
_DEFINITION = "(case_id) WHERE (kind = 'covered_devices' AND to_value IS NULL)"


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        # Fresh install: create_all builds the table with the indexes the model declares.
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _NAME, _TABLE, _DEFINITION)


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_NAME}"))
