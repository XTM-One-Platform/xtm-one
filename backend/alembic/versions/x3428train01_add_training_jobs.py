"""add training_jobs, training_job_metrics, training_components (#3428)

Fine-tuning from the Evaluation module: a job trains a LoRA adapter on a pinned
dataset version on one runner; its metrics arrive as rows; each runner's
installed trainer is one row. Purely additive: three new tables, no change to
an existing column, so the previous release's pods ignore them.

Revision ID: x3428train01
Revises: x3420ghds0001
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "x3428train01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "x3420ghds0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JOBS = "training_jobs"
_METRICS = "training_job_metrics"
_COMPONENTS = "training_components"
# The tables the new foreign keys point at: their triggers install there.
_REFERENCED = ("users", "datasets", "runners")


def _has_table(conn, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n"
            ),
            {"n": name},
        ).scalar()
    )


def _uuid(name: str, *args, **kwargs) -> sa.Column:
    """A UUID column; *args* carries its constraints, such as a ``ForeignKey``."""
    return sa.Column(name, postgresql.UUID(as_uuid=True), *args, **kwargs)


def _ts(name: str, **kwargs) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **kwargs)


def upgrade() -> None:
    conn = op.get_bind()
    # Idempotency probe: fresh installs run create_all + stamp head (this body
    # never executes), and a crashed replica may retry.
    if _has_table(conn, _JOBS) and _has_table(conn, _METRICS) and _has_table(conn, _COMPONENTS):
        return

    # The foreign keys install their triggers on the referenced tables under a
    # SHARE ROW EXCLUSIVE lock an in-flight write blocks: clear the holders,
    # then the lock_timeout belt makes a racing one fail fast (retried by the
    # startup runner) instead of queueing every writer behind the DDL.
    for table in _REFERENCED:
        terminate_lock_holders(conn, table)
    set_lock_timeout(conn)

    op.create_table(
        _JOBS,
        _uuid("id", primary_key=True),
        _uuid("user_id", sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("method", sa.String(10), nullable=False),
        sa.Column("base_model", sa.String(300), nullable=False),
        sa.Column("adapter", sa.String(10), nullable=False, server_default="lora"),
        sa.Column("lr_scheduler_type", sa.String(40), nullable=False, server_default="cosine"),
        sa.Column("lora_target_modules", sa.JSON(), nullable=True),
        sa.Column("hyperparameters", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("system_prompt", sa.Text(), nullable=True),
        _uuid("dataset_id", sa.ForeignKey("datasets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("dataset_version", sa.Integer(), nullable=True),
        sa.Column("dataset_family", sa.String(32), nullable=True),
        _uuid("source_run_id", nullable=True),
        sa.Column("dpo_max_score", sa.Float(), nullable=True),
        sa.Column("eval_ratio", sa.Float(), nullable=False, server_default="0.1"),
        sa.Column("split_seed", sa.Integer(), nullable=False, server_default="42"),
        sa.Column("train_entry_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("eval_entry_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("train_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("eval_rows", sa.Integer(), nullable=False, server_default="0"),
        _uuid("runner_id", sa.ForeignKey("runners.id", ondelete="SET NULL"), nullable=True),
        sa.Column("trainer_version", sa.String(128), nullable=True),
        _uuid("start_command_id", nullable=True),
        _ts("cancel_requested_at", nullable=True),
        sa.Column("phase", sa.String(40), nullable=True),
        sa.Column("progress", sa.JSON(), nullable=True),
        sa.Column("latest_gpus", sa.JSON(), nullable=True),
        sa.Column("log_tail", sa.JSON(), nullable=True),
        sa.Column("artifact", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        _ts("started_at", nullable=True),
        _ts("finished_at", nullable=True),
        _ts("last_event_at", nullable=True),
        _ts("created_at", nullable=True, server_default=sa.text("now()")),
        _ts("updated_at", nullable=True, server_default=sa.text("now()")),
        if_not_exists=True,
    )
    op.create_index("ix_training_jobs_status", _JOBS, ["status"], if_not_exists=True)
    op.create_index("ix_training_jobs_runner_id", _JOBS, ["runner_id"], if_not_exists=True)

    op.create_table(
        _METRICS,
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        _uuid("job_id", sa.ForeignKey(f"{_JOBS}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("step", sa.Integer(), nullable=True),
        sa.Column("data", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        _ts("created_at", nullable=True, server_default=sa.text("now()")),
        if_not_exists=True,
    )
    op.create_index("ix_training_job_metrics_job_id_id", _METRICS, ["job_id", "id"], if_not_exists=True)

    op.create_table(
        _COMPONENTS,
        _uuid("runner_id", sa.ForeignKey("runners.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("docker_version", sa.String(64), nullable=True),
        sa.Column("gpus", sa.JSON(), nullable=True),
        sa.Column("installed_version", sa.String(128), nullable=True),
        sa.Column("installed_image_id", sa.String(100), nullable=True),
        sa.Column("installed_digests", sa.JSON(), nullable=True),
        sa.Column("previous_version", sa.String(128), nullable=True),
        sa.Column("installing_version", sa.String(128), nullable=True),
        sa.Column("last_install_error", sa.Text(), nullable=True),
        _ts("last_install_requested_at", nullable=True),
        _uuid("running_job_id", nullable=True),
        sa.Column("auto_update", sa.Boolean(), nullable=False, server_default=sa.true()),
        _ts("reported_at", nullable=True),
        _ts("created_at", nullable=True, server_default=sa.text("now()")),
        if_not_exists=True,
    )


def downgrade() -> None:
    conn = op.get_bind()
    # Dropping the tables removes their foreign key triggers from the
    # referenced tables under ACCESS EXCLUSIVE: the belt makes a busy one fail fast.
    set_lock_timeout(conn)
    for table in (_METRICS, _COMPONENTS, _JOBS):
        if _has_table(conn, table):
            op.drop_table(table, if_exists=True)
