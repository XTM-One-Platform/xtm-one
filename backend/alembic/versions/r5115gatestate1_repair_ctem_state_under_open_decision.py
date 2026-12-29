"""repair the CTEM cases moved out of waiting_decision while their decision stayed open (#5115)

A ticket (#4974), a treatment plan or an applied change (#5115) no longer takes a case out of
``waiting_decision`` while a person's decision of the case is open. The cases moved before those
rules go back to ``waiting_decision`` here, with a history entry naming the open decision, and
every open ``ctem:`` decision with an ``ask.deadline`` and no ``due_at`` gets that deadline as its
due date so the stale flag and the past-due reminder see it:
``app.services.ctem_gate_state_repair``. No DDL. A second run changes nothing; demo cases are left
out.

Downgrade: reverts the moves this migration wrote (their state event carries its stamp) on cases
still standing where it put them, removes those events, and clears the due dates it wrote.

Revision ID: r5115gatestate1
Revises: s5082findpush1
Create Date: 2026-12-12 04:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "r5115gatestate1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5082findpush1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    from app.core.migration_ddl import set_lock_timeout
    from app.services.ctem.repairs import gate_state_repair as repair

    conn = op.get_bind()
    if not repair.has_tables(conn):
        return
    set_lock_timeout(conn)
    repair.repair(conn)


def downgrade() -> None:
    from app.core.migration_ddl import set_lock_timeout
    from app.services.ctem.repairs import gate_state_repair as repair

    conn = op.get_bind()
    if not repair.has_tables(conn):
        return
    set_lock_timeout(conn)
    repair.undo(conn)
