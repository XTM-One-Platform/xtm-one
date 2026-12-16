"""exposure findings: the description a finding's source gives

#5951: a finding kept a title and a main value, never its source's own
description (a GitHub code scanning rule's help, a Dependabot or repository
advisory's text, a Wiz issue's, rule's or CVE's description, a Snyk issue's).
The finding keeps it now in ``description`` (text, null when the source gave
none), written by each delivery or sync, and the OpenCRQ findings push sends it
when the connected OpenCRQ takes it. The rows already stored get it at their
next delivery or sync: no backfill.

Lock profile: one nullable column without a default is a catalog change (no
table rewrite), added under ``terminate_lock_holders`` and ``set_lock_timeout``
(rule 5), skipped when it exists.

Downgrade drops ``description``.

Revision ID: f5951desc01
Revises: o5929orgcats02
Create Date: 2026-12-16 16:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import column_exists, set_lock_timeout, terminate_lock_holders

revision: str = "f5951desc01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "o5929orgcats02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    if not column_exists(conn, "exposure_findings", "description"):
        terminate_lock_holders(conn, "exposure_findings")
        set_lock_timeout(conn)
        op.execute(sa.text("ALTER TABLE exposure_findings ADD COLUMN IF NOT EXISTS description TEXT"))


def downgrade() -> None:
    conn = op.get_bind()
    if column_exists(conn, "exposure_findings", "description"):
        terminate_lock_holders(conn, "exposure_findings")
        set_lock_timeout(conn)
        op.execute(sa.text("ALTER TABLE exposure_findings DROP COLUMN IF EXISTS description"))
