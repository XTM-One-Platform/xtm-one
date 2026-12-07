# SPDX-License-Identifier: Apache-2.0

"""Agent trajectories held by dataset entries, for fine-tuning (``dev-docs/training.md`` > Trajectories)."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class DatasetTrajectory(Base):
    """One agent run as a conversation: what a dataset entry trains a model to redo.

    Built from the LLM trace of an evaluation result
    (``services/evaluation/training/trajectories.py``) and never edited: a
    training job freezes the ids it trains on, so the row outlives the entry it
    was built for (``entry_id`` has no foreign key) and goes with its dataset.
    """

    __tablename__ = "dataset_trajectories"
    __table_args__ = (
        Index("ix_dataset_trajectories_dataset_id", "dataset_id"),
        Index("ix_dataset_trajectories_entry_id", "entry_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    # The live entry the trajectory was built for.
    entry_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    # The conversation in the OpenAI chat shape, as an OpenAI-compatible
    # endpoint receives it from the agent loop: system, user, assistant (with
    # ``tool_calls``) and tool (``tool_call_id``) messages, the last one the
    # agent's answer; and the function tools the agent was offered.
    messages: Mapped[list] = mapped_column(JSON, nullable=False)
    tools: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # What the lists and the preview show without reading the conversation.
    assistant_turns: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tool_names: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    characters: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Where it comes from: the evaluation result whose agent trace it is, and
    # the score that selected it (``score_metric`` NULL: the judge's). No
    # foreign key: a run deleted later leaves the trajectory as it is.
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    score_metric: Mapped[str | None] = mapped_column(String(100), nullable=True)
    source_evaluation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_result_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_trace_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    agent_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
