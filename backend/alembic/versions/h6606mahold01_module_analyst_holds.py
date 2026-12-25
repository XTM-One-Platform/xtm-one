"""Platform Health Module Analyst: each reservation gets an owner and an end

Issue #6606 (design ``dev-docs/platform-health.md`` section 12.5):
``health_module_analyst_holds``, one row per model call in flight, with the run that
makes it and an expiry. The ``reserved_*`` columns of ``health_module_analyst_spend``
become the sum of the live rows, so an amount a dead worker left on them is dropped the
next time the ledger is locked.

Nothing is backfilled. Lock profile: one empty table, no foreign key, no lock on an
existing table. Re-running the body after an interruption is safe (``IF NOT EXISTS``).
The column set mirrors ``app/models/health_analysis.py``, so a fresh install's
``create_all`` and this body agree.

Revision ID: h6606mahold01
Revises: h6576mccap01
Create Date: 2026-12-25 10:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "h6606mahold01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "h6576mccap01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_HOLDS = "health_module_analyst_holds"


def upgrade() -> None:
    set_lock_timeout(op.get_bind())
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_HOLDS} (
            id UUID PRIMARY KEY,
            run_id UUID,
            day VARCHAR(12) NOT NULL,
            month VARCHAR(12) NOT NULL,
            tokens BIGINT NOT NULL,
            cost_usd NUMERIC(16, 6) NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL
        )
        """
    )


def downgrade() -> None:
    set_lock_timeout(op.get_bind())
    op.execute(f"DROP TABLE IF EXISTS {_HOLDS}")
