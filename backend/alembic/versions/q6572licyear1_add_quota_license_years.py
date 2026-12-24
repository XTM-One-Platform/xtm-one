"""add quota_license_years

The yearly license ceiling is counted from the license anniversary (issue
#6572). ``quota_license_years`` keeps what the calendar-year counter held when
each contract year began.

Lock profile: ``CREATE TABLE`` of a new table with no foreign key takes no lock
any other session holds. Dropping it (downgrade) takes ACCESS EXCLUSIVE on the
table itself, so the downgrade follows the canonical recipe. Fresh installs run
``create_all`` + ``stamp head``: the body never executes there.

Revision ID: q6572licyear1
Revises: e6545dcerr01
Create Date: 2026-12-24 09:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "q6572licyear1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "e6545dcerr01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "quota_license_years"


def _table_exists(conn: sa.Connection, table: str) -> bool:
    # Scoped to the active schema - information_schema spans ALL schemas.
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :table"
            ),
            {"table": table},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _table_exists(conn, _TABLE):
        return
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            usage_type VARCHAR(30) NOT NULL,
            start_at TIMESTAMPTZ NOT NULL,
            count_at_start INTEGER NOT NULL,
            PRIMARY KEY (usage_type, start_at)
        )
        """
    )


def downgrade() -> None:
    conn = op.get_bind()
    if not _table_exists(conn, _TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
