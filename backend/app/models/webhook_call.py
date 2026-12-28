# SPDX-License-Identifier: Apache-2.0

"""The inbound webhook calls, beside the audit log and kept for the same time.

Tables of their own, not rows of ``audit_logs``: a call has no user, which an
audit entry requires, and there are far more of them. Written by
``services/webhook_call_store.py``, purged with the audit log
(``services/audit_retention.py``).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, Text, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class WebhookCall(Base):
    """One call kept one by one. Never its body, a header other than the user agent, or a secret."""

    __tablename__ = "webhook_calls"
    __table_args__ = (
        # The page's order, its time range and the purge.
        Index("ix_webhook_calls_received_at", "received_at", "id"),
        # From a run to the call that started it.
        Index("ix_webhook_calls_runs", "runs", postgresql_using="gin", postgresql_where=text("runs <> '{}'")),
        # From an integration, an agent or an assignment to the calls that reached it.
        Index("ix_webhook_calls_reached_keys", "reached_keys", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    route: Mapped[str] = mapped_column(Text, nullable=False)
    #: ``kind:id`` of what was called, empty when it is unknown.
    target: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    event: Mapped[str] = mapped_column(Text, nullable=False)
    #: The sender's IP address (personal data), empty when it is unknown.
    address: Mapped[str] = mapped_column(Text, nullable=False)
    user_agent: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    proofs: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    reason_code: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    runs: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=False)
    # Empty or NULL on the calls recorded before these columns existed: shown as not recorded.
    method: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    #: The address called, its query values and secret path parts masked.
    url: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    #: What it reached (``services/webhook_call_reach.py``), and ``kind:id`` of each object for the filters.
    reached: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    reached_keys: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list, server_default="{}")


class WebhookCallCount(Base):
    """The calls of one hour that share a verdict, an outcome, a provider, a target and a sender address."""

    __tablename__ = "webhook_call_counts"

    # The hour first: the primary key serves the time range and the purge.
    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    verdict: Mapped[str] = mapped_column(Text, primary_key=True)
    outcome: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    target: Mapped[str] = mapped_column(Text, primary_key=True)
    address: Mapped[str] = mapped_column(Text, primary_key=True)
    calls: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: Those of ``calls`` that have a row in ``webhook_calls``.
    kept: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: What these calls reached, with how many of them reached each object.
    reached: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
