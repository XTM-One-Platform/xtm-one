"""add ctem_cases.sla_provisional: the SLA of an unproven case is indicative (#4312)

While the newest scoping verdict of a case is ``unproven`` its SLA is
provisional: the sweep raises no ``ctem_case.sla_breached`` and the case shows
its due date without a countdown or an escalated mark. The flag is written by
the scoping verdict note; every existing case starts ``false`` (today's
behaviour) and is set on its next scoping verdict.

A constant server default: no table rewrite on PostgreSQL 11+, no row read.
Lock-safe recipe: idempotency probe -> terminate_lock_holders ->
set_lock_timeout -> guarded DDL.

Revision ID: r4312slaprov01
Revises: r4280inboxdl01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "r4312slaprov01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r4280inboxdl01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_cases"
_COLUMN = "sla_provisional"


def _existing(conn: sa.engine.Connection) -> set[str] | None:
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return None
    return {c["name"] for c in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    existing = _existing(conn)
    if existing is None or _COLUMN in existing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} BOOLEAN NOT NULL DEFAULT false")


def downgrade() -> None:
    conn = op.get_bind()
    existing = _existing(conn)
    if existing is None or _COLUMN not in existing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
