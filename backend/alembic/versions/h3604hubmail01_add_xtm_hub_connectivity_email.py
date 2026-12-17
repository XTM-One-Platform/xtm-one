"""add the connectivity-loss email armed flag to xtm_hub_registrations

XTM One emails the administrators once when the XTM Hub registration has had no
successful check for 24 hours. ``xtm_hub_should_send_connectivity_email`` is the
one-shot "armed" flag, as in OpenCTI's settings: true means a notification may be
sent, it is cleared when the notification is claimed and set again as soon as the
Hub answers active. Every existing row starts armed (the column default), with no
backfill: the clock is ``last_check_at``, which XTM One mode stamps only on an
active answer.

Lock profile: ``ADD COLUMN ... NOT NULL DEFAULT true`` is metadata-only on
PostgreSQL 11+ (a constant default, no rewrite), but the ALTER still takes
ACCESS EXCLUSIVE on ``xtm_hub_registrations``, read by every dashboard load, so
an open transaction that merely read it would queue the ALTER behind itself in a
rolling deploy. Canonical pre-flight: idempotency probe -> terminate_lock_holders
-> set_lock_timeout -> guarded DDL.

Revision ID: h3604hubmail01
Revises: c6055gateitem1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "h3604hubmail01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "c6055gateitem1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "xtm_hub_registrations"
_COLUMN = "xtm_hub_should_send_connectivity_email"


def _column_exists(conn, table: str, column: str) -> bool:
    # Scoped to the active schema: information_schema.columns spans every
    # schema, and a same-named table elsewhere must not skip the ADD COLUMN.
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :table AND column_name = :column"
            ),
            {"table": table, "column": column},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} BOOLEAN NOT NULL DEFAULT TRUE")


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
