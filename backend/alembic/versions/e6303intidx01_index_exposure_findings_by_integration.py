"""Index exposure_findings by (organization_id, integration_id, state, last_seen_at) for the intake (#6303).

``exposure_findings.intake_counts`` reads, per integration of the Sources intake, its newest open
sighting since the start of its latest counted day (``ORDER BY last_seen_at DESC LIMIT 1``). The
table had no index leading on the integration under the organization, so each of those reads walked
``ix_exposure_findings_org_last_seen`` backwards through every other integration's sightings; on
ctem.one the UNION ALL of them hit the statement timeout (57014) and ``GET /exposure-findings/intake``
answered 500. On this index each read is one descent.

Built in place (``create_index_in_place``, a performance index: a build past its lock or statement
timeout is logged and ``_ensure_model_indexes`` builds the model-declared index after the upgrade),
never concurrently under the migration lock (``test_no_new_migration_builds_an_index_concurrently``).
Idempotent (``IF NOT EXISTS``) and reversible.

Revision ID: e6303intidx01
Revises: c6283sigidx01
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "e6303intidx01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "c6283sigidx01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "exposure_findings"
_INDEX = "ix_exposure_findings_org_integration_seen"


def _has_table(conn: sa.engine.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": _TABLE},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, _TABLE, "(organization_id, integration_id, state, last_seen_at)")


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    conn.execute(sa.text(f"DROP INDEX IF EXISTS {_INDEX}"))
