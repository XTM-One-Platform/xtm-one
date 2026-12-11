"""organizations: the primary organization exists on every platform (#5043)

Every CTEM signal, finding and case belongs to the primary organization, which was
created only when someone saved the organization context. On a platform where nobody
did, every listener delivery was dropped. This migration inserts the primary
organization ("My organization", renamable in Settings) where none exists; a platform
that has one is untouched (same id, same name). The startup provisioning and the
listeners create it too, so a fresh install (``create_all`` + ``stamp head``) has it.

Data only, no DDL: one bounded insert behind an idempotency probe (run twice, same
result). The row carries a fixed id so the downgrade removes exactly the row this
migration wrote, and only while nothing references it yet (a signal, a finding, a
profile version...): a row that already holds data is kept, never cascaded away.

Revision ID: s5043primaryorg1
Revises: s4973inboxlane1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "s5043primaryorg1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s4973inboxlane1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organizations"
#: The id of the row this migration inserts, so the downgrade removes that row alone.
PRIMARY_ID = "5043a5e1-0000-4000-8000-000000005043"
DEFAULT_NAME = "My organization"


def _has_table(conn: sa.engine.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": _TABLE},
        ).scalar()
    )


def _has_primary(conn: sa.engine.Connection) -> bool:
    return bool(conn.execute(sa.text("SELECT 1 FROM organizations WHERE role = 'primary'")).scalar())


def create_primary(conn: sa.engine.Connection) -> bool:
    """Insert the primary organization when none exists; ``True`` when a row was written."""
    if not _has_table(conn) or _has_primary(conn):
        return False
    conn.execute(
        sa.text(
            "INSERT INTO organizations (id, name, role, criticality, monitoring) "
            "VALUES (CAST(:id AS uuid), :name, 'primary', 'critical', 'off') ON CONFLICT DO NOTHING"
        ),
        {"id": PRIMARY_ID, "name": DEFAULT_NAME},
    )
    return _has_primary(conn)


def _referencing_columns(conn: sa.engine.Connection) -> list[tuple[str, str]]:
    """Every (table, column) of the schema with a single-column foreign key to ``organizations.id``."""
    rows = conn.execute(
        sa.text(
            "SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
            "WHERE c.contype = 'f' AND c.confrelid = to_regclass('organizations') "
            "AND array_length(c.conkey, 1) = 1"
        )
    ).all()
    return [(str(table), str(column)) for table, column in rows]


def remove_primary(conn: sa.engine.Connection) -> bool:
    """Delete the row :func:`create_primary` wrote, while nothing references it; ``True`` when deleted."""
    if not _has_table(conn):
        return False
    if not conn.execute(
        sa.text("SELECT 1 FROM organizations WHERE id = CAST(:id AS uuid)"), {"id": PRIMARY_ID}
    ).scalar():
        return False
    for table, column in _referencing_columns(conn):
        # The names come from pg_constraint (regclass text, attname), never from input.
        query = f'SELECT 1 FROM {table} WHERE "{column}" = CAST(:id AS uuid) LIMIT 1'  # noqa: S608
        used = conn.execute(sa.text(query), {"id": PRIMARY_ID}).scalar()
        if used:
            return False
    conn.execute(sa.text("DELETE FROM organizations WHERE id = CAST(:id AS uuid)"), {"id": PRIMARY_ID})
    return True


def upgrade() -> None:
    create_primary(op.get_bind())


def downgrade() -> None:
    remove_primary(op.get_bind())
