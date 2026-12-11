"""add who connected XTM One and the Hub organization to xtm_hub_registrations

The registration now records who connected the platform (the name and id of the
administrator whose session registered it) and the name of the XTM Hub
organization it is linked to (read from the Hub's connectivity refresh). All
three columns are nullable, as every existing registration: a registration made
before, or by the trial deployer, has no person, and the organization name
fills in at the next check.

Lock profile: nullable columns are metadata-only, but the ALTER still takes
ACCESS EXCLUSIVE on ``xtm_hub_registrations``, read by every dashboard load, so
an open transaction that merely read it would queue the ALTER behind itself in
a rolling deploy. Canonical pre-flight: idempotency probe ->
terminate_lock_holders -> set_lock_timeout -> guarded DDL. ``connected_by_id``
carries no foreign key: the name is kept with it, and a deleted user must not
touch the registration.

Revision ID: h3597hubconn01
Revises: t4872softinst1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "h3597hubconn01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "t4872softinst1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "xtm_hub_registrations"
_COLUMNS = {
    "connected_by_id": "UUID",
    "connected_by_name": "VARCHAR(255)",
    "hub_organization_name": "VARCHAR(255)",
}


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
    missing = [name for name in _COLUMNS if not _column_exists(conn, _TABLE, name)]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in missing:
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {name} {_COLUMNS[name]}")


def downgrade() -> None:
    conn = op.get_bind()
    present = [name for name in _COLUMNS if _column_exists(conn, _TABLE, name)]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in present:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {name}")
