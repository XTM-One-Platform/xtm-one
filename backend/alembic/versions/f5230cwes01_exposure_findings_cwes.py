"""exposure findings: the CWE ids a finding's source names

#5230: Snyk, GitHub code scanning and Dependabot name the CWE of a finding
(``CWE-89``); it reached the signal evidence only. The finding keeps it now in
``cwes`` (a JSON list of ``CWE-<n>``, null when none was read), written by each
delivery or sync, and the OpenCRQ findings push sends it when the connected
OpenCRQ takes it (opencrq#788). The rows already stored get it at their next
delivery or sync: no backfill.

Lock profile: one nullable column without a default is a catalog change (no
table rewrite), added under ``terminate_lock_holders`` and ``set_lock_timeout``
(rule 5), skipped when it exists.

Downgrade drops ``cwes``.

Revision ID: f5230cwes01
Revises: f5228sev01
Create Date: 2026-12-13 10:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "f5230cwes01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "f5228sev01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    if not column_exists(conn, "exposure_findings", "cwes"):
        terminate_lock_holders(conn, "exposure_findings")
        set_lock_timeout(conn)
        op.execute(sa.text("ALTER TABLE exposure_findings ADD COLUMN IF NOT EXISTS cwes JSON"))


def downgrade() -> None:
    conn = op.get_bind()
    if column_exists(conn, "exposure_findings", "cwes"):
        terminate_lock_holders(conn, "exposure_findings")
        set_lock_timeout(conn)
        op.execute(sa.text("ALTER TABLE exposure_findings DROP COLUMN IF EXISTS cwes"))
