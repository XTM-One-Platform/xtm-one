"""ctem_signals: the subject index ends in ``id`` for the batch's related-signals read (#6359).

The scope gate's decision batch reads the related signals of each subject it decides
(``organization_id``, ``subject_kind``, ``lower(subject_ref)``, the first signals by ``id``, a
``LIMIT``). On ``ix_ctem_signals_org_subject`` each read fetched and sorted every signal of the
subject; one ranked query over the batch's subjects held the pass's connection 17-21 s on ctem.one
(20 Dec 2026) and the lookup retry decided no row.

* ``ix_ctem_signals_org_subject_id``: ``(organization_id, subject_kind, lower(subject_ref), id)``,
  so a subject's read is one descent that stops at its limit.
* ``ix_ctem_signals_org_subject`` dropped: a prefix of the new index, which serves every read it served.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an INVALID residue dropped
  first); the old index is dropped with ``IF EXISTS`` only once the new one is valid.
* Lock-safe - the build runs in its own ``autocommit_block``; never concurrently under the migration
  lock. A failed build is left to the model index reconciliation (the index is declared on the
  model) and the old index is kept, so the reads stay served.
* Reversible - the downgrade rebuilds the old index, then drops the new one under the lock_timeout belt.

Revision ID: f6359relidx01
Revises: c6349costdept1
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "f6359relidx01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "c6349costdept1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NEW = "ix_ctem_signals_org_subject_id"
_NEW_DEFINITION = "(organization_id, subject_kind, lower(subject_ref), id)"
_OLD = "ix_ctem_signals_org_subject"
_OLD_DEFINITION = "(organization_id, subject_kind, lower(subject_ref))"


def _has_table(conn: sa.engine.Connection) -> bool:
    return sa.inspect(conn).has_table(_TABLE)


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        # Fresh install: create_all builds the table with the indexes the model declares.
        return
    with op.get_context().autocommit_block():
        built = create_index_in_place(conn, _NEW, _TABLE, _NEW_DEFINITION)
        if built:
            terminate_lock_holders(conn, _TABLE)
            conn.execute(sa.text("SELECT set_config('lock_timeout', '5s', false)"))
            conn.execute(sa.text(f"DROP INDEX IF EXISTS {_OLD}"))


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _OLD, _TABLE, _OLD_DEFINITION)
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_NEW}"))
