"""add agents.deprecated_handover_agent_ids

The handover targets an agent keeps in its configuration but no longer
reaches: its owner lost access to them, or a company-managed agent's target
is no longer company-managed. They grant nothing at run time and every
handover view marks them deprecated; the list is recomputed whenever access
changes, so a target shared back is active again.

Additive, nothing backfilled: a NULL list deprecates nothing, so every
configured handover keeps granting what it granted before the upgrade. Until
now a configured handover was the grant until a clean-up removed it, and some
access changes never ran one (a role change, the user-admin tools): such a
handover stays active until its agent is next judged, at its next write or
access change.

Lock profile: a nullable column without a default is metadata-only, but the
ALTER still takes ACCESS EXCLUSIVE on ``agents``, a hot table (every chat turn
and run reads it). Canonical pre-flight: idempotency probe ->
terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Revision ID: z2607dephov01
Revises: f5257prodids01
"""

from collections.abc import Sequence

from alembic import op
from app.core.migration_ddl import (column_exists, set_lock_timeout,
                                    terminate_lock_holders)

# revision identifiers, used by Alembic.
revision: str = "z2607dephov01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "f5257prodids01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "agents"
_COLUMN = "deprecated_handover_agent_ids"


def upgrade() -> None:
    conn = op.get_bind()
    if column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} JSON")


def downgrade() -> None:
    conn = op.get_bind()
    if not column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
