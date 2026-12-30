"""add a person's usual presentation template and theme (#7413)

``users.preferred_presentation_template_id`` (UUID) and
``users.preferred_presentation_theme`` (``dark`` / ``light``), both NULL until
the person saves a choice: a new deck in a chat is then created with them
instead of asking (``services/presentation_preference.py``). No foreign key:
a deleted template stays readable as "saved, and gone".

Lock safety: canonical recipe - idempotency probe + early return, then
``terminate_lock_holders`` + ``set_lock_timeout``, then ``ADD COLUMN IF NOT
EXISTS``, nullable with no default (metadata only, no table rewrite). No
index: read with its user. No row is written.
Reversible: ``downgrade`` drops the columns.

Revision ID: p7413usualtpl1
Revises: h7355heldlvl1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "p7413usualtpl1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "h7355heldlvl1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "users"
_COLUMNS = {
    "preferred_presentation_template_id": "UUID",
    "preferred_presentation_theme": "VARCHAR(20)",
}


def _present(conn: sa.Connection) -> set[str] | None:
    """The columns already there; ``None`` when the table is not (a fresh install builds it whole)."""
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return None
    return {column["name"] for column in inspector.get_columns(_TABLE)} & set(_COLUMNS)


def upgrade() -> None:
    conn = op.get_bind()
    present = _present(conn)
    if present is None or len(present) == len(_COLUMNS):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name, kind in _COLUMNS.items():
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {name} {kind}")


def downgrade() -> None:
    conn = op.get_bind()
    if not _present(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in _COLUMNS:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {name}")
