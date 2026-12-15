"""exposure findings: the affected software of a finding

#5293: a vulnerability finding read ``CVE-2026-74985 151.0.0.0`` in every
findings table: the software the CVE hits was in the reader's evidence (Defender's
vendor and software, a dependency's package) and never reached the finding. The
finding keeps it now in ``software_vendor`` and ``software_product`` (a package's
``software_ecosystem`` and ``software_purl`` too), written by each delivery or
sync, and shown in the Software column of every findings table.

The rows already stored get both columns and the new main value at their next
read: every findings reader upserts its whole read (Defender, GitLab, Snyk,
Aikido, dependency matches), which rewrites ``main_value`` from the row. No
backfill: the stored rows do not carry the software to fill it from.

Lock profile: four nullable columns without a default are a catalog change (no
table rewrite), added under ``terminate_lock_holders`` and ``set_lock_timeout``
(rule 5), each skipped when it exists.

Downgrade drops the four columns.

Revision ID: f5293soft01
Revises: t5258tbeh01
Create Date: 2026-12-13 12:50:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "f5293soft01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "t5258tbeh01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Written out: a migration never imports a constant later releases may change.
COLUMNS = (
    ("software_vendor", 200),
    ("software_product", 300),
    ("software_ecosystem", 50),
    ("software_purl", 500),
)


def upgrade() -> None:
    conn = op.get_bind()
    missing = [(name, size) for name, size in COLUMNS if not column_exists(conn, "exposure_findings", name)]
    if not missing:
        return
    terminate_lock_holders(conn, "exposure_findings")
    set_lock_timeout(conn)
    for name, size in missing:
        op.execute(sa.text(f"ALTER TABLE exposure_findings ADD COLUMN IF NOT EXISTS {name} VARCHAR({size})"))


def downgrade() -> None:
    conn = op.get_bind()
    present = [name for name, _ in COLUMNS if column_exists(conn, "exposure_findings", name)]
    if not present:
        return
    terminate_lock_holders(conn, "exposure_findings")
    set_lock_timeout(conn)
    for name in present:
        op.execute(sa.text(f"ALTER TABLE exposure_findings DROP COLUMN IF EXISTS {name}"))
