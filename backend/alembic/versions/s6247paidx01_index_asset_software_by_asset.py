"""Index organization_asset_software by (organization_id, asset_id), covering the index read (#6247).

``ctem_primary_assets.load_index`` reads the installed software of the assets that reach a
primary asset: ``WHERE organization_id = :org AND asset_id = ANY(:asset_ids)`` for the columns
``product_key, product, version``. The table had no index leading on ``asset_id`` under the
organization (only the unique ``(asset_id, vendor_key, product_key, version)`` and
``(organization_id, product_key, version)``), and on ctem.one the read of about 2,470 assets
hit the primary's statement timeout (57014), so the case list lost its primary assets.

The index carries the read columns (``INCLUDE``), so the read is answered from it alone.
Built in place (``create_index_in_place``, a performance index: a build past its lock or statement
timeout is logged and ``_ensure_model_indexes`` builds the model-declared index after the upgrade),
never concurrently under the migration lock (``test_no_new_migration_builds_an_index_concurrently``).

Revision ID: s6247paidx01
Revises: v4614runvar1
Create Date: 2026-12-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "s6247paidx01"
down_revision: str | None = "v4614runvar1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organization_asset_software"
_INDEX = "ix_organization_asset_software_org_asset"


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
        create_index_in_place(
            conn,
            _INDEX,
            _TABLE,
            "(organization_id, asset_id) INCLUDE (product_key, product, version)",
        )


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    conn.execute(sa.text(f"DROP INDEX IF EXISTS {_INDEX}"))
