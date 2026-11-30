"""decision delegations: an administrator lets a named agent answer decisions

Adds ``decision_delegations`` (#2878): one row per agent an administrator lets
answer, on their behalf, the decisions of one fleet or one workspace. The
column set mirrors ``app/models/decision_delegation.py``: a fresh install runs
``create_all`` + ``stamp head`` while an existing install runs this body, and
the two must converge.

**Lock safety.** A new table whose foreign keys point at ``agents`` and
``users`` (no write on them): idempotency probe and early return,
``set_lock_timeout``, guarded DDL. The downgrade drops the table with the same
recipe.

Revision ID: d2878decdeleg1
Revises: d2736intdeliv1
Create Date: 2026-11-28 21:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "d2878decdeleg1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "d2736intdeliv1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "decision_delegations"


def _table_exists(conn: sa.engine.Connection, table: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :table"
            ),
            {"table": table},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _table_exists(conn, _TABLE):
        return
    set_lock_timeout(conn)
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            id UUID PRIMARY KEY,
            scope_type VARCHAR(20) NOT NULL,
            scope_id UUID NOT NULL,
            delegate_agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
            on_behalf_of_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            note TEXT NOT NULL DEFAULT '',
            granted_at TIMESTAMPTZ NOT NULL,
            revoked_at TIMESTAMPTZ NULL,
            revoked_by UUID NULL REFERENCES users(id) ON DELETE SET NULL,
            CONSTRAINT ck_decision_delegations_scope_type CHECK (scope_type IN ('fleet', 'workspace'))
        )
        """
    )
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_decision_delegations_active_agent "
        f"ON {_TABLE} (delegate_agent_id) WHERE revoked_at IS NULL"
    )


def downgrade() -> None:
    conn = op.get_bind()
    if not _table_exists(conn, _TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
