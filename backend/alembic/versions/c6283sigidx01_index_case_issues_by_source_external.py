"""Index ctem_case_issues by (source, external_id) for the case signal member read (#6283).

The case list view build reads the signals its cases hold (``ctem_cases_source._case_signal_rows``):
first the ``signal`` member ids from ``ctem_case_issues``, then the signals by primary key in
bounded batches. The table had no index leading on ``source`` (only the unique
``(case_id, source, external_id)`` and ``(case_id)``), so the member read scanned the table.

Built in place (``create_index_in_place``, a performance index: a build past its lock or statement
timeout is logged and ``_ensure_model_indexes`` builds the model-declared index after the upgrade),
never concurrently under the migration lock (``test_no_new_migration_builds_an_index_concurrently``).
Idempotent (``IF NOT EXISTS``) and reversible.

Revision ID: c6283sigidx01
Revises: e6248fcount01
Create Date: 2026-12-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "c6283sigidx01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "e6248fcount01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_case_issues"
_INDEX = "ix_ctem_case_issues_source_external"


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
        create_index_in_place(conn, _INDEX, _TABLE, "(source, external_id)")


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    conn.execute(sa.text(f"DROP INDEX IF EXISTS {_INDEX}"))
