"""ctem_signals: the index that matches findings to the cases of their signals (#7344)

Each page of findings names the case its signals joined. The match is on the source's own id, which no
index held, so every page read each signal of the organization.

* ``ix_ctem_signals_case_external``: ``(organization_id, source_external_id)``, the signals of a case only.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an INVALID residue
  dropped first); the drop is ``IF EXISTS``.
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock ends with the
  build. It reads the table once. A failed build is left to the model index reconciliation (the
  index is declared on the model). The drop runs under the lock_timeout belt.
* Reversible - the downgrade drops the index.
* No row is written.

Revision ID: s7344caseext1
Revises: m7335receipt01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "s7344caseext1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "m7335receipt01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NAME = "ix_ctem_signals_case_external"
_DEFINITION = "(organization_id, source_external_id) WHERE (case_id IS NOT NULL)"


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
