"""ctem_signals: the sources that saw each signal kept beside the row (#6303)

The activity per source (``ctem_signals.activity_by_source``, read by ``GET /ctem-signals/paths`` on every CTEM
screen) loaded the evidence of every signal of the organization to read one key of it. On a large table it held the
database for seconds, and every read beside it waited. ``ctem_signals`` gets ``source_keys``, derived by the row
trigger that already keeps the reason code and the CVE ids (``app/services/ctem_signal_filter_keys.py``, #6880).

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - the column is added ``IF NOT EXISTS`` and the trigger is replaced only when the column was missing.
* Lock-light - one nullable column with no default and a trigger: catalog changes, no rewrite and no scan, under the
  ``lock_timeout`` belt. No index: the read counts every signal.
* No row is written here: the worker fills the existing rows after the start (``ctem_upgrade_repairs``), 200 a
  transaction, and the read answers right whatever is filled.
* Reversible - the downgrade drops the trigger, its function and the column. The release it goes back to finds no
  trigger at its start and installs its own (``_ensure_ctem_signal_filter_keys``).

Revision ID: s6303sigsrc01
Revises: r6869duesetby1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import column_exists, set_lock_timeout, terminate_lock_holders
from app.services.ctem.signals import signal_filter_keys as keys

revision: str = "s6303sigsrc01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "r6869duesetby1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_COLUMN = "source_keys"


def _has_table(conn: sa.engine.Connection) -> bool:
    return sa.inspect(conn).has_table(_TABLE)


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        # Fresh install: create_all builds the table, and the startup installs the trigger.
        return
    if column_exists(conn, _TABLE, _COLUMN) and keys.trigger_present(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} TEXT[]"))
    keys.install(conn)


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    keys.drop(conn)
    op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}"))
