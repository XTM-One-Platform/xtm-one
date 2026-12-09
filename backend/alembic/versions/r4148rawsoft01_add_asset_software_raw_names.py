"""add organization_asset_software.raw_vendor and raw_product (#4148)

What an endpoint source reported for an installation before it was made
readable: a Microsoft Store app's package signing certificate subject and its
package identity name. Two empty-string defaults, catalogue-only: the next
store rebuild (``needs_upgrade_rebuild`` probes the certificate publishers)
fills them.

Revision ID: r4148rawsoft01
Revises: a3270skver01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "r4148rawsoft01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "a3270skver01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organization_asset_software"
_COLUMNS = (("raw_vendor", "VARCHAR(200)"), ("raw_product", "VARCHAR(300)"))


def _existing(conn: sa.engine.Connection) -> set[str] | None:
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return None
    return {c["name"] for c in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    existing = _existing(conn)
    if existing is None:
        return
    missing = [(name, kind) for name, kind in _COLUMNS if name not in existing]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name, kind in missing:
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {name} {kind} NOT NULL DEFAULT ''")


def downgrade() -> None:
    conn = op.get_bind()
    existing = _existing(conn)
    if existing is None:
        return
    present = [name for name, _kind in _COLUMNS if name in existing]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in present:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {name}")
