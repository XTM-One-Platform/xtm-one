"""Index exposure_findings by external id and by asset for the open versions (#6303).

Two reads of ``exposure_findings`` had no index on ctem.one:

- the findings of a case's signals (the case page's asset table and its Findings tab) match on
  ``(lower(source_provider), external_id)``: no index leads on ``external_id``, so each open of a case
  with signals read every finding of the organization, 3.5 to 14 s.
  ``ix_exposure_findings_org_external`` answers it;
- the running versions the open endpoint findings recorded (``ctem_primary_assets.load_index``) read
  every finding of about 2,470 devices and hit the statement timeout (57014), so the primary asset
  links were unread. ``ix_exposure_findings_open_versions`` is partial and carries the read columns.

Built in place (``create_index_in_place``, performance indexes: a build past its lock or statement
timeout is logged and ``_ensure_model_indexes`` builds the model-declared index after the upgrade),
never concurrently under the migration lock (``test_no_new_migration_builds_an_index_concurrently``).
Idempotent (``IF NOT EXISTS``) and reversible.

Revision ID: e6303extidx01
Revises: h3604hubmail01
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "e6303extidx01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "h3604hubmail01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "exposure_findings"
_INDEXES = {
    "ix_exposure_findings_org_external": "(organization_id, external_id)",
    "ix_exposure_findings_open_versions": (
        "(organization_id, asset_id) INCLUDE (source_provider, finding_key, installed_version)"
        " WHERE kind = 'vulnerability' AND state = 'open' AND installed_version IS NOT NULL"
    ),
}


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
        for index, definition in _INDEXES.items():
            create_index_in_place(conn, index, _TABLE, definition)


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for index in _INDEXES:
        conn.execute(sa.text(f"DROP INDEX IF EXISTS {index}"))
