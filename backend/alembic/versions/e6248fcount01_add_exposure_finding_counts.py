"""add exposure_finding_counts - the findings counts kept on write, read by the by-day chart and the intake (#6248)

``findings_by_day`` and ``intake_counts`` grouped the whole ``exposure_findings``
table of the organization on every page load and timed out (57014) at production
size. They now read ``exposure_finding_counts``, kept exact by three row triggers
on ``exposure_findings`` (``app/services/exposure_finding_counts.py``).

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - ``CREATE TABLE IF NOT EXISTS``; the triggers and the counts are
  rebuilt only when a trigger is missing (a re-run with them present is a no-op).
* Lock-light - the table is new. The rebuild holds ``SHARE ROW EXCLUSIVE`` on
  ``exposure_findings`` only while it empties the counts, installs the triggers
  and exports its snapshot (milliseconds; writers wait, readers do not), after
  ``terminate_lock_holders`` and under a 5 s ``lock_timeout``. The aggregate is
  read from the exported snapshot with no lock held, then added on top of the
  deltas the triggers wrote meanwhile, so the counts are exact.
* Reversible - the downgrade drops the triggers, their functions and the table.

Revision ID: e6248fcount01
Revises: v4614runvar1
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders
from app.services import exposure_finding_counts as counts

revision: str = "e6248fcount01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "v4614runvar1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CREATE_TABLE = (
    "CREATE TABLE IF NOT EXISTS exposure_finding_counts ("
    " organization_id UUID NOT NULL,"
    " metric VARCHAR(12) NOT NULL,"
    " day DATE NOT NULL,"
    " kind VARCHAR(20) NOT NULL,"
    " source_provider VARCHAR(40) NOT NULL,"
    " integration_id VARCHAR(64) NOT NULL,"
    " findings INTEGER NOT NULL DEFAULT 0,"
    " closed INTEGER NOT NULL DEFAULT 0,"
    " last_seen_at TIMESTAMP WITH TIME ZONE,"
    " PRIMARY KEY (organization_id, metric, day, kind, source_provider, integration_id))"
)


def upgrade() -> None:
    conn = op.get_bind()
    with op.get_context().autocommit_block():
        conn.exec_driver_sql(_CREATE_TABLE)
        if counts.triggers_present(conn):
            return
    counts.rebuild(conn.engine, before_lock=lambda c: terminate_lock_holders(c, "exposure_findings"))


def downgrade() -> None:
    conn = op.get_bind()
    terminate_lock_holders(conn, "exposure_findings")
    set_lock_timeout(conn)
    counts.drop(conn)
    op.execute("DROP TABLE IF EXISTS exposure_finding_counts")
