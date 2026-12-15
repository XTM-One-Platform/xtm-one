# SPDX-License-Identifier: Apache-2.0

"""An administrator's delegation of decision answering to a named agent (#2878).

An administrator who agrees with a decision while talking to an agent should
not have to open the card to click it. A :class:`DecisionDelegation` lets one
named agent answer, on that administrator's behalf, the decisions of one fleet
or one workspace: a work item waiting for a person, a paused run, a tool
approval. Default off: no row, no delegation.

The agent answers through the path a click takes
(``decision_router.answer_decision``) as the delegating administrator, so the
recipient rule of each engine still applies; the answer is stamped "answered by
agent X on behalf of Y" and audited. A delegation never changes a fleet's
autonomy level or pins (``services.fleet_autonomy`` is not touched), and it is
revoked by setting ``revoked_at``: a revoked row answers nothing and stays for
the audit.
"""

import uuid
from datetime import UTC, datetime

from app.core.database import Base
from sqlalchemy import (CheckConstraint, DateTime, ForeignKey, Index, String,
                        Text, text)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

#: What a delegation covers: the decisions of one fleet, or of one workspace.
DELEGATION_SCOPES: tuple[str, ...] = ("fleet", "workspace")


def _now() -> datetime:
    return datetime.now(UTC)


class DecisionDelegation(Base):
    """One agent allowed to answer one scope's decisions on an administrator's behalf."""

    __tablename__ = "decision_delegations"
    __table_args__ = (
        CheckConstraint("scope_type IN ('fleet', 'workspace')", name="ck_decision_delegations_scope_type"),
        Index(
            "ix_decision_delegations_active_agent",
            "delegate_agent_id",
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    scope_type: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The fleet or workspace id (no foreign key: a scope deleted leaves a row that covers nothing).
    scope_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    delegate_agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    #: The administrator the agent answers as; an answer is refused once they are no longer one.
    on_behalf_of_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    note: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
