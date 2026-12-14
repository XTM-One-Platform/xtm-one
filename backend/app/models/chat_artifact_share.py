# SPDX-License-Identifier: Apache-2.0

"""ChatArtifactShare - who may open a chat artifact outside its conversation (#5194, slice 8).

An artifact is a text file of a conversation and every revision of it: the
files of the SAME name in the SAME conversation (the file store with revisions
is the artifact store, ``api/v1/chat_artifacts.py``). Its sharing is one row
per artifact, keyed by ``(conversation_id, filename)``, so a version saved
after the share is shared too, and the grants are the three-tier visibility
every shareable work carries (``VisibilityColumns``): people and groups with a
tier (``read_only`` opens and exports, ``config`` also saves versions) and the
company-managed switch, an administrator's act.

Sharing an artifact never shares the conversation it came from: the grants
reach the artifact's files alone (``file_access.can_read_file``).
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.visibility import VisibilityColumns


class ChatArtifactShare(VisibilityColumns, Base):
    """The audience of one chat artifact, every version of it included."""

    __tablename__ = "chat_artifact_shares"
    __table_args__ = (
        UniqueConstraint("conversation_id", "filename", name="uq_chat_artifact_shares_artifact"),
        Index("ix_chat_artifact_shares_is_company_managed", "is_company_managed"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: The owner of the conversation: who shared it, and who keeps managing it.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    #: The artifact's name: every file of this name in the conversation is one of its versions.
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )
