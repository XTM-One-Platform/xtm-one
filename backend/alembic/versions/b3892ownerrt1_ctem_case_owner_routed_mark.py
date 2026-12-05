"""add ctem_cases.owner_routed, remove the no-op owner events

The case sweep's owner pass wrote an ``owner`` event every time it routed a
case, even when the owner did not change, and kept routing the cases routed to
a fallback again whenever an inventory or profile sync touched a timestamp: the
History of such a case filled with "X -> X" rows every morning (#3892).
``ctem_cases.owner_routed`` is the routing mark the sweep now keeps on the case
(``ctem_case_owner.routed_mark``), so no event is needed to keep a case out of
the next pass.

The cleanup removes the system ``owner`` events whose owner did not change and
that repeat the owner event before them on the same case (same owner, reason
and evidence). The first owner event of each case is never removed, and the
newest one left carries the same reason and evidence as the newest removed, so
the case read explains the owner as before.

Lock profile: ``ADD COLUMN ... VARCHAR`` with no default is metadata-only but
takes ACCESS EXCLUSIVE on ``ctem_cases``, read by every sweep: canonical
pre-flight (idempotency probe, terminate_lock_holders, set_lock_timeout). The
cleanup deletes by id in bounded batches (row locks only). The downgrade drops
the column; the removed events carried no information and are not restored.

Revision ID: b3892ownerrt1
Revises: z3877presence1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "b3892ownerrt1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3877presence1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_cases"
_COLUMN = "owner_routed"
_BATCH = 5000

# The system owner events that change nothing and repeat the owner event before them.
_NO_OP_OWNER_EVENTS = sa.text(
    """
    SELECT id FROM (
        SELECT id, actor, from_value, to_value, reason, evidence,
               ROW_NUMBER() OVER w AS n,
               LAG(to_value) OVER w AS previous_to,
               LAG(reason) OVER w AS previous_reason,
               LAG(evidence) OVER w AS previous_evidence
        FROM ctem_case_events
        WHERE kind = 'owner'
        WINDOW w AS (PARTITION BY case_id ORDER BY at, id)
    ) owner_events
    WHERE n > 1
      AND actor = 'system'
      AND from_value IS NOT DISTINCT FROM to_value
      AND to_value IS NOT DISTINCT FROM previous_to
      AND reason IS NOT DISTINCT FROM previous_reason
      AND evidence IS NOT DISTINCT FROM previous_evidence
    LIMIT :batch
    """
)


def _column_exists(conn: sa.engine.Connection, table: str, column: str) -> bool:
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


def remove_no_op_owner_events(conn: sa.engine.Connection) -> int:
    """Delete the no-op system owner events in batches of ``_BATCH``; how many were removed."""
    removed = 0
    while True:
        ids = [row[0] for row in conn.execute(_NO_OP_OWNER_EVENTS, {"batch": _BATCH})]
        if not ids:
            return removed
        conn.execute(sa.text("DELETE FROM ctem_case_events WHERE id = ANY(:ids)"), {"ids": ids})
        removed += len(ids)


def upgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn, _TABLE, _COLUMN):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} VARCHAR(40)")
    remove_no_op_owner_events(conn)


def downgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
