"""move the CTEM cases parked on evidence requests at the upgrade (#3887)

A case in scoping with an open evidence request waits on the person asked
(``waiting_decision``) and goes back to ``analyzing`` once every request is
answered (``ctem_case_status.after_evidence_request``). The cases parked
before that rule existed move here, at the upgrade, in keyset batches and
with no cap, dated at their oldest open request so the waiting clock shows
the real wait: ``app.services.ctem_evidence_wait_backfill``. No DDL. A second
run moves nothing; a case waiting on a gate, past scoping, closed or demo is
never moved. The hourly case sweep stays the safety net for answers written
by other paths.

Downgrade: reverts the moves this migration wrote (their state event carries
its stamp) on cases still standing where it put them, and removes those events.

Revision ID: c3887evwait1
Revises: b3892ownerrt1
Create Date: 2026-12-05 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c3887evwait1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "b3892ownerrt1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    from app.core.migration_ddl import set_lock_timeout
    from app.services.ctem.repairs import evidence_wait_backfill as backfill

    conn = op.get_bind()
    if not backfill.has_tables(conn):
        return
    set_lock_timeout(conn)
    backfill.backfill(conn)


def downgrade() -> None:
    from app.core.migration_ddl import set_lock_timeout
    from app.services.ctem.repairs import evidence_wait_backfill as backfill

    conn = op.get_bind()
    if not sa.inspect(conn).has_table("ctem_case_events"):
        return
    set_lock_timeout(conn)
    backfill.undo(conn)
