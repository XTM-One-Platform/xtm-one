# SPDX-License-Identifier: Apache-2.0

"""Fine-tuning models (#3428): training jobs, their metrics, and the trainer
each runner has installed.

Contract: ``dev-docs/training.md``. A job trains a LoRA adapter on a pinned
dataset version, on one runner, in the trainer image that runner installed; the
runner relays the trainer's events, which land as ``training_job_metrics``
rows and the job's live summary columns.

Jobs are an Evaluation-module entity, administrators only, as evaluations are,
with the three-tier visibility column set: sharing decides which
administrators' Training page lists a job (``dev-docs/training.md`` > Access).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.visibility import VisibilityColumns

# ── Vocabularies (single source of truth) ───────────────────────────────────

TRAINING_METHODS: tuple[str, ...] = ("sft", "dpo")
TRAINING_ADAPTERS: tuple[str, ...] = ("lora", "qlora")

# draft: saved, never started. queued: the start command is on its way to the
# runner. running: the runner reported the container started. The three last
# are terminal.
TRAINING_STATUSES: tuple[str, ...] = (
    "draft",
    "queued",
    "running",
    "completed",
    "failed",
    "cancelled",
)
TRAINING_TERMINAL_STATUSES: tuple[str, ...] = ("completed", "failed", "cancelled")
TRAINING_ACTIVE_STATUSES: tuple[str, ...] = ("queued", "running")

# What a metric row holds: a trainer log (train / eval / summary) or a GPU sample.
TRAINING_METRIC_KINDS: tuple[str, ...] = ("train", "eval", "summary", "gpu")

# The training plan (``dev-docs/training.md`` > Planning board): how urgent a
# job is, lowest first, and the lowest held-out verdict that lets it be
# delivered (``held_out.VERDICTS`` minus ``chaotic``, best first).
TRAINING_PRIORITIES: tuple[str, ...] = ("low", "normal", "high", "urgent")
TRAINING_ACCEPTANCE_VERDICTS: tuple[str, ...] = ("much_better", "better", "similar")


def _now() -> datetime:
    return datetime.now(UTC)


class TrainingJob(VisibilityColumns, Base):
    __tablename__ = "training_jobs"
    __table_args__ = (
        Index("ix_training_jobs_status", "status"),
        Index("ix_training_jobs_runner_id", "runner_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft")

    # What is trained, and how (validated by services/evaluation/training/config.py).
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    base_model: Mapped[str] = mapped_column(String(300), nullable=False)
    adapter: Mapped[str] = mapped_column(String(10), nullable=False, default="lora")
    lr_scheduler_type: Mapped[str] = mapped_column(String(40), nullable=False, default="cosine")
    lora_target_modules: Mapped[list | str | None] = mapped_column(JSON, nullable=True)
    # Fused MoE expert weights (3D parameters) to train, by name; None: none.
    lora_target_parameters: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Let the trainer run the model repository's own code (its tokenizer...).
    trust_remote_code: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa.false())
    hyperparameters: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)

    # The data: a dataset version, split at creation; DPO also reads one
    # evaluation run's answers (the rejected side).
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("datasets.id", ondelete="SET NULL"), nullable=True
    )
    dataset_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dataset_family: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dpo_max_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    eval_ratio: Mapped[float] = mapped_column(Float, nullable=False, default=0.1)
    split_seed: Mapped[int] = mapped_column(Integer, nullable=False, default=42)
    # Frozen dataset_version_entries ids of each split: the held-out ones are
    # the entries an evaluation of the trained model may score on.
    train_entry_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    eval_entry_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    train_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    eval_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Frozen with the split: ``{dataset_version_entry id: dataset_trajectories
    # id}`` of the entries that train as a whole agent run (SFT only). NULL or
    # empty: every row is single-turn.
    trajectory_ids: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Scoring the trained model on the held-out entries (#3873): the evaluation
    # to score in (NULL: not asked; no FK, an evaluation deleted later leaves
    # the job as it is), the answers the trainer relays per subject
    # (``{"fine_tuned"|"base": {entry_id: {"answer", "cut"}}}``, never served
    # to the page), and where the scoring stands (``held_out.py``).
    evaluation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    held_out_answers: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    held_out_scoring: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Where it runs.
    runner_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runners.id", ondelete="SET NULL"), nullable=True
    )
    trainer_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    start_command_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Live summary, written as the runner relays events.
    phase: Mapped[str | None] = mapped_column(String(40), nullable=True)
    progress: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    latest_gpus: Mapped[list | None] = mapped_column(JSON, nullable=True)
    log_tail: Mapped[list | None] = mapped_column(JSON, nullable=True)
    artifact: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # The plan (``services/evaluation/training/plan.py``): what the job must
    # achieve (the brief an agent delivering it reads), how urgent it is, when
    # it may start (NULL: as soon as its runner is free), the lowest held-out
    # verdict that delivers it (NULL: any completed training), when
    # ``training_job.due`` was raised for that start, and its delivery (the
    # adapter handed over, with a note: where it is served, what was decided).
    objective: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[str] = mapped_column(String(10), nullable=False, default="normal", server_default="normal")
    planned_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acceptance_verdict: Mapped[str | None] = mapped_column(String(20), nullable=True)
    due_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TrainingJobMetric(Base):
    """One trainer log or GPU sample of a job, in arrival order."""

    __tablename__ = "training_job_metrics"
    __table_args__ = (Index("ix_training_job_metrics_job_id_id", "job_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("training_jobs.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TrainingComponent(Base):
    """The trainer a runner has installed, as it last reported it."""

    __tablename__ = "training_components"

    runner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runners.id", ondelete="CASCADE"), primary_key=True
    )
    docker_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    gpus: Mapped[list | None] = mapped_column(JSON, nullable=True)
    installed_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    installed_image_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    installed_digests: Mapped[list | None] = mapped_column(JSON, nullable=True)
    previous_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    installing_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_install_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_install_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    running_job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Off: this runner is updated only on a click.
    auto_update: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.true()
    )
    reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
