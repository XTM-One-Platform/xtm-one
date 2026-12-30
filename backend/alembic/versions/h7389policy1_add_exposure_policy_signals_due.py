"""decide the signals held for their scope again when the criticality settings change (#7389)

* ``exposure_policy_settings.signals_due_at``: when the criticality settings of the exposure policy last
  changed, until the signals held for their scope are decided again. Nullable, no default.
* Every saved policy is marked due once: the rule that combines the two criticalities changes with this
  release, so the signals the former one held are decided again, within the opening budget of the recheck.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - the column is probed first, and only the run that adds it marks the rows.
* Lock-safe - one metadata-only ``ADD COLUMN`` under the lock_timeout belt; the table holds one row per
  organization.
* Reversible - the downgrade drops the column.

Revision ID: h7389policy1
Revises: p7413usualtpl1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "h7389policy1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "p7413usualtpl1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE, _COLUMN = "exposure_policy_settings", "signals_due_at"


def _has_column(conn: sa.Connection) -> bool | None:
    """Whether the column is there; ``None`` when the table is not (a fresh install builds it whole)."""
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return None
    return _COLUMN in {c["name"] for c in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    if _has_column(conn) is not False:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} TIMESTAMPTZ")
    op.execute("UPDATE exposure_policy_settings SET signals_due_at = now() WHERE signals_due_at IS NULL")


def downgrade() -> None:
    conn = op.get_bind()
    if _has_column(conn):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
