"""ctem_signals: the reason code and the CVE ids kept beside the row, indexed (#6880)

The ``reason_code`` and ``cve`` filters of the signals loaded the decision and the evidence of every signal of the
organization and timed out (57014) on a large table. ``ctem_signals`` gets two small columns, derived by one row
trigger (``app/services/ctem_signal_filter_keys.py``), and three indexes:

* ``ix_ctem_signals_org_reason``: ``(organization_id, reason_code)``;
* ``ix_ctem_signals_named_cves``: GIN on ``named_cves``;
* ``ix_ctem_signals_keys_unfilled``: the rows written before the trigger, which the fill walks and the filters still
  read the slow way. Empty once the fill is complete.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - the columns and the trigger are added only when one is missing, the indexes are built with
  ``create_index_in_place`` (``IF NOT EXISTS``, an INVALID residue dropped first).
* Lock-light - two nullable columns with no default and a trigger: catalog changes, no rewrite and no scan, under the
  ``lock_timeout`` belt, committed before the first index starts.
* Each index is built in its own ``autocommit_block``: writes wait for that one build, reads do not. The columns are
  still ``NULL`` on every row, so a build reads the rows alone, never a decision or an evidence.
* No row is written here: the worker fills the existing rows after the start (``ctem_upgrade_repairs``), 200 a
  transaction, and the filters answer right whatever is filled.
* Reversible - the downgrade drops the indexes, the trigger, its function and the columns: all derived.

Revision ID: r6880sigkeys1
Revises: r6761intr01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import column_exists, create_index_in_place, set_lock_timeout, terminate_lock_holders
from app.services.ctem.signals import signal_filter_keys as keys

revision: str = "r6880sigkeys1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "r6761intr01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_COLUMNS = {"reason_code": "TEXT", "named_cves": "TEXT[]"}
_INDEXES = {
    "ix_ctem_signals_org_reason": "(organization_id, reason_code)",
    "ix_ctem_signals_named_cves": "USING gin (named_cves)",
    "ix_ctem_signals_keys_unfilled": "(id) WHERE named_cves IS NULL",
}


def _has_table(conn: sa.engine.Connection) -> bool:
    return sa.inspect(conn).has_table(_TABLE)


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        # Fresh install: create_all builds the table, and the startup installs the trigger.
        return
    if not (all(column_exists(conn, _TABLE, name) for name in _COLUMNS) and keys.trigger_present(conn)):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        for name, kind in _COLUMNS.items():
            op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {name} {kind}"))
        keys.install(conn)
    for name, definition in _INDEXES.items():
        with op.get_context().autocommit_block():
            create_index_in_place(conn, name, _TABLE, definition)


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in _INDEXES:
        op.execute(sa.text(f"DROP INDEX IF EXISTS {name}"))
    keys.drop(conn)
    for name in _COLUMNS:
        op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {name}"))
