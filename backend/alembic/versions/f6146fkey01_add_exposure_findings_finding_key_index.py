"""add ix_exposure_findings_org_finding_key - a CVE search reads its finding key by equality (#6146)

``list_exposure_findings(query="CVE-...")`` scanned six lowered LIKE patterns over
the whole ``exposure_findings`` table of the organization and hit the 30 s
statement timeout on a large table. A CVE-shaped query is now the finding key
itself, read by equality; this index serves it (the unique key leads with the
source provider and the integration, so it does not).

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - ``create_index_in_place`` probes the index first and drops an
  INVALID leftover before building it.
* Lock-light - a plain in-place build inside an autocommit block, under the
  helper's bounded lock and statement timeouts; ``required=False``: a failed
  build does not stop startup, the model index reconciliation builds it after
  the upgrade (the index is declared on the model).
* Reversible - the downgrade drops the index, under ``set_lock_timeout``.

Revision ID: f6146fkey01
Revises: i6106handoff1
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout

revision: str = "f6146fkey01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "i6106handoff1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "exposure_findings"
_INDEX = "ix_exposure_findings_org_finding_key"


def upgrade() -> None:
    conn = op.get_bind()
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, _TABLE, "(organization_id, finding_key)")


def downgrade() -> None:
    conn = op.get_bind()
    set_lock_timeout(conn)
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
