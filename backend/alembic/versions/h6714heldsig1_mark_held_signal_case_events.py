"""mark the CTEM case events of a signal the case held, never took in (#6714)

A hold of #5618, #5902, #5935, #5961 or #5971 leaves the signal on the
watchlist and writes a ``signal`` event on the case. Until #6714 only its
English reason told it from a signal that joined the case, so the History said
it joined. The stored events get here the ``to`` value the holds now write
(``ctem_cases.SIGNAL_HELD_CLOSED`` and ``SIGNAL_HELD_ACCEPTED``), read once
from the reason the platform wrote.

No DDL: one row UPDATE per value on ``ctem_case_events``. A second run changes
nothing.

Downgrade: nothing to write back, the previous release does not read the ``to``
of a ``signal`` event.

Revision ID: h6714heldsig1
Revises: c6669maindept1
Create Date: 2026-12-26 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "h6714heldsig1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "c6669maindept1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The value of each hold, by the end of the reason its event was stored with.
HELD_REASONS: dict[str, str] = {
    "held_closed": "%: case kept resolved (#%",
    "held_accepted": "%: case kept accepted, %",
}
_MARK = sa.text(
    "UPDATE ctem_case_events SET to_value = :held "
    "WHERE kind = 'signal' AND actor = 'system' AND to_value IS NULL AND reason LIKE :reason"
)


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table("ctem_case_events"):
        return
    set_lock_timeout(conn)
    for held, reason in HELD_REASONS.items():
        conn.execute(_MARK, {"held": held, "reason": reason})


def downgrade() -> None:
    """Nothing to write back: the previous release does not read this value."""
