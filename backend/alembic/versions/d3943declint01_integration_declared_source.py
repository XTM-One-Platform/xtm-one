"""integrations.declared_source: integrations declared by the deployment (#3943)

``declared`` while the deployment configuration (XTM_INTEGRATIONS) lists the
integration, ``removed`` once it no longer does; NULL for an integration a
person created. Nullable with no default, so the ADD is a catalog-only change
and every existing row reads "created by a person".

Revision ID: d3943declint01
Revises: c3976cbom01
Create Date: 2026-12-06 09:50:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "d3943declint01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "c3976cbom01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "integrations"
_COLUMN = "declared_source"


def _columns(conn: sa.engine.Connection) -> set[str] | None:
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return None
    return {c["name"] for c in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    present = _columns(conn)
    if present is None or _COLUMN in present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} VARCHAR(20)")


def downgrade() -> None:
    conn = op.get_bind()
    present = _columns(conn)
    if present is None or _COLUMN not in present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
