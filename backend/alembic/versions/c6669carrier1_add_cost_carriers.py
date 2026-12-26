"""add cost_carriers, who carries the quota and the cost of an agent or a fleet

One dated row per decision (issue #6669): the person who carries the agentic
quota and the cost of an agent or of a fleet's home agents from
``effective_from`` on; no person ends it from that instant. No foreign key: the
usage of an agent, a fleet or a person deleted since keeps its history.

Lock profile: ``CREATE TABLE`` and its indexes on a new, empty table.

Revision ID: c6669carrier1
Revises: s6666selfitem1
Create Date: 2026-12-26 09:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "c6669carrier1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s6666selfitem1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "cost_carriers"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            id UUID PRIMARY KEY,
            agent_id UUID,
            fleet_id UUID,
            user_id UUID,
            effective_from TIMESTAMPTZ NOT NULL,
            set_by UUID,
            created_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT ck_cost_carriers_one_entity CHECK ((agent_id IS NULL) <> (fleet_id IS NULL))
        )
        """
    )
    for column in ("agent_id", "fleet_id", "user_id"):
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_{column} ON {_TABLE} ({column})")


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
