"""add dataset_trajectories and training_jobs.trajectory_ids

A dataset entry can hold a whole agent run (system prompt, tool definitions,
every assistant turn with its tool calls, every tool result, the answer), built
from the LLM trace of an evaluation result, and a fine-tuning job freezes the
trajectories it trains on (``dev-docs/training.md`` > Trajectories).

``dataset_trajectories`` is a new table. Its one foreign key, to ``datasets``
(the rows go with their dataset), takes a SHARE ROW EXCLUSIVE lock there, which
does not conflict with readers: the CREATE runs under the lock_timeout belt, no
pre-flight on ``datasets``. ``entry_id`` and the source ids carry no key.

``training_jobs.trajectory_ids`` is one nullable column (NULL: a job of
single-turn rows, as every existing job): metadata-only, but the ALTER takes
ACCESS EXCLUSIVE on a table every job page and runner report reads. Canonical
pre-flight: idempotency probe -> terminate_lock_holders -> set_lock_timeout ->
guarded DDL.

Revision ID: ztrajrows0001
Revises: z3879pqcloss01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

# revision identifiers, used by Alembic.
revision: str = "ztrajrows0001"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3879pqcloss01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "dataset_trajectories"
_JOBS = "training_jobs"
_COLUMN = "trajectory_ids"


def _has_table(conn, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n"
            ),
            {"n": name},
        ).scalar()
    )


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


def _uuid(name: str, *args, **kwargs) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), *args, **kwargs)


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _TABLE):
        set_lock_timeout(conn)
        op.create_table(
            _TABLE,
            _uuid("id", primary_key=True),
            _uuid("dataset_id", sa.ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False),
            _uuid("entry_id", nullable=True),
            sa.Column("messages", sa.JSON(), nullable=False),
            sa.Column("tools", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("assistant_turns", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tool_calls", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tool_names", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("characters", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("score", sa.Float(), nullable=True),
            sa.Column("score_metric", sa.String(100), nullable=True),
            _uuid("source_evaluation_id", nullable=True),
            _uuid("source_run_id", nullable=True),
            _uuid("source_result_id", nullable=True),
            _uuid("source_trace_id", nullable=True),
            _uuid("source_agent_id", nullable=True),
            sa.Column("agent_name", sa.String(255), nullable=True),
            sa.Column("model", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True, server_default=sa.text("now()")),
            if_not_exists=True,
        )
    # No-ops once they exist: the startup create_all builds the table with them.
    op.create_index("ix_dataset_trajectories_dataset_id", _TABLE, ["dataset_id"], if_not_exists=True)
    op.create_index("ix_dataset_trajectories_entry_id", _TABLE, ["entry_id"], if_not_exists=True)

    if not _column_exists(conn, _JOBS, _COLUMN):
        terminate_lock_holders(conn, _JOBS)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_JOBS} ADD COLUMN IF NOT EXISTS {_COLUMN} JSON")


def downgrade() -> None:
    conn = op.get_bind()
    if _column_exists(conn, _JOBS, _COLUMN):
        terminate_lock_holders(conn, _JOBS)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_JOBS} DROP COLUMN IF EXISTS {_COLUMN}")
    if _has_table(conn, _TABLE):
        # Dropping the table drops its key's triggers on ``datasets``.
        set_lock_timeout(conn)
        op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
