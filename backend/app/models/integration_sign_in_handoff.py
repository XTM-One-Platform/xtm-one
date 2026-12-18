# SPDX-License-Identifier: Apache-2.0

"""A sign-in handoff: one designated person signs an integration in (#6106).

The integration's owner (or an administrator) names one user to run its
OAuth sign-in with their own account. The row is that user's sign-in-only
access: it lets them see the integration's name and run Connect, nothing else
(no tool, no configuration, no credential, no binding, no sharing). One
pending handoff per integration; the row is deleted when the sign-in
succeeds, is cancelled or expires (the audit log keeps the history).
Contract: ``dev-docs/integration-sign-in-handoff.md``.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class IntegrationSignInHandoff(Base):
    __tablename__ = "integration_sign_in_handoffs"
    __table_args__ = (
        UniqueConstraint("integration_id", name="uq_integration_sign_in_handoffs_integration"),
        Index("ix_integration_sign_in_handoffs_signer", "signer_user_id"),
        Index("ix_integration_sign_in_handoffs_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    integration_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("integrations.id", ondelete="CASCADE"), nullable=False
    )
    #: The one person who may sign in.
    signer_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: Who asked: notified at the sign-in, the cancel and the expiry.
    requested_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: The agent whose tool call asked, if any: a participant of the
    #: ``integration.connected`` event, so its listeners hear it.
    requested_by_agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    #: The requester's optional words to the signer (never a credential).
    message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
