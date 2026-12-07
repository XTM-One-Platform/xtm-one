"""add training_jobs.lora_target_parameters and training_jobs.trust_remote_code

A training job can now name the fused MoE expert weights its LoRA trains
(``lora_target_parameters``, NULL: none, as before) and let the trainer run the
model repository's own code (``trust_remote_code``, false for every existing
job, as before) (#3862).

Lock profile: a nullable column, and a NOT NULL one with a constant default,
are both metadata-only, but the ALTER still takes ACCESS EXCLUSIVE on
``training_jobs``, read by every job page and runner report, so an open
transaction that merely read it would queue the ALTER behind itself in a
rolling deploy. Canonical pre-flight: idempotency probe ->
terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Revision ID: x3862trmoe01
Revises: z3610mcat01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "x3862trmoe01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3610mcat01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "training_jobs"
_COLUMNS = {
    "lora_target_parameters": "JSON",
    "trust_remote_code": "BOOLEAN NOT NULL DEFAULT false",
}


def _column_exists(conn, table: str, column: str) -> bool:
    # Scoped to the active schema: information_schema.columns spans every
    # schema, and a same-named table elsewhere must not skip the ADD COLUMN.
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :table AND column_name = :column"
            ),
            {"table": table, "column": column},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    missing = [name for name in _COLUMNS if not _column_exists(conn, _TABLE, name)]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in missing:
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {name} {_COLUMNS[name]}")


def downgrade() -> None:
    conn = op.get_bind()
    present = [name for name in _COLUMNS if _column_exists(conn, _TABLE, name)]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in present:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {name}")
