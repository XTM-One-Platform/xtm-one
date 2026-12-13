"""a sync may run once: frequency ``once`` on organization_context_syncs

#5308: an inventory import is a sync with the schedule ``once``: queued at
save, run once, then listed with no next run, editable to a repeating
schedule like any other sync. The check constraint on ``frequency`` widens to
accept it. Every stored row already satisfies the new rule, so the constraint
is added NOT VALID then validated, which takes no lock that blocks readers.

Revision ID: v5308once01
Revises: s5261soft01
Create Date: 2026-12-13 14:10:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "v5308once01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5261soft01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organization_context_syncs"
_NAME = "ck_organization_context_syncs_frequency_valid"


def _swap(rule: str) -> None:
    conn = op.get_bind()
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    conn.execute(sa.text(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_NAME}"))
    conn.execute(sa.text(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_NAME} CHECK ({rule}) NOT VALID"))
    conn.execute(sa.text(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_NAME}"))


def upgrade() -> None:
    _swap("frequency IN ('once', 'hourly', 'daily', 'weekly')")


def downgrade() -> None:
    # A one-off sync has no repeating schedule to fall back on: it becomes a disabled daily sync.
    op.get_bind().execute(
        sa.text(
            "UPDATE organization_context_syncs SET frequency = 'daily', enabled = false, next_run_at = NULL "
            "WHERE frequency = 'once'"
        )
    )
    _swap("frequency IN ('hourly', 'daily', 'weekly')")
