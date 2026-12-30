"""decide the signals held on an asset again when a person changes its level (#7355)

* ``organization_asset_records.signals_due_at``: when a person changed the criticality, the group or
  the tags of a record, until the signals held on it are decided again. Nullable, no default, no
  backfill: only the next change writes it. ``ix_organization_asset_records_signals_due`` holds the
  records that owe it, none at first.
* ``ix_ctem_signals_held_assets``: the signals held for their scope, by the names of the assets they
  were matched to (GIN), so a change counts and finds its own signals.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - each step probes first; the indexes are built with ``create_index_in_place``
  (``IF NOT EXISTS``, an INVALID residue dropped first).
* Lock-safe - one metadata-only ``ADD COLUMN`` under the lock_timeout belt, then each index in its own
  ``autocommit_block``, so its SHARE lock ends with the build. The GIN build reads the decision of
  the held signals once. A failed build is left to the model index reconciliation.
* Reversible - the downgrade drops the indexes and the column.
* No row is written.

Revision ID: h7355heldlvl1
Revises: m7335receipt01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "h7355heldlvl1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "m7335receipt01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RECORDS, _SIGNALS = "organization_asset_records", "ctem_signals"
_COLUMN = "signals_due_at"
_DUE_INDEX = "ix_organization_asset_records_signals_due"
_HELD_INDEX = "ix_ctem_signals_held_assets"
_HELD_DEFINITION = (
    "USING gin (((decision -> 'reconcile' -> 'assets')::jsonb))"
    " WHERE (state = 'watchlist'"
    " AND reason_code IN ('primary_asset_below_policy', 'criticality_unknown', 'below_scope_threshold'))"
)


def _has_column(conn: sa.Connection) -> bool | None:
    """Whether the column is there; ``None`` when the table is not (a fresh install builds it whole)."""
    inspector = sa.inspect(conn)
    if not inspector.has_table(_RECORDS):
        return None
    return _COLUMN in {c["name"] for c in inspector.get_columns(_RECORDS)}


def upgrade() -> None:
    conn = op.get_bind()
    present = _has_column(conn)
    if present is None:
        return
    if not present:
        terminate_lock_holders(conn, _RECORDS)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_RECORDS} ADD COLUMN IF NOT EXISTS {_COLUMN} TIMESTAMPTZ")
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _DUE_INDEX, _RECORDS, f"({_COLUMN}) WHERE {_COLUMN} IS NOT NULL")
    if sa.inspect(conn).has_table(_SIGNALS):
        with op.get_context().autocommit_block():
            create_index_in_place(conn, _HELD_INDEX, _SIGNALS, _HELD_DEFINITION)


def downgrade() -> None:
    conn = op.get_bind()
    if sa.inspect(conn).has_table(_SIGNALS):
        terminate_lock_holders(conn, _SIGNALS)
        set_lock_timeout(conn)
        op.execute(sa.text(f"DROP INDEX IF EXISTS {_HELD_INDEX}"))
    if _has_column(conn):
        terminate_lock_holders(conn, _RECORDS)
        set_lock_timeout(conn)
        op.execute(sa.text(f"DROP INDEX IF EXISTS {_DUE_INDEX}"))
        op.execute(f"ALTER TABLE {_RECORDS} DROP COLUMN IF EXISTS {_COLUMN}")
