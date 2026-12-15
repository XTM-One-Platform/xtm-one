# SPDX-License-Identifier: Apache-2.0

"""The ticket behaviours of the CTEM cases, one per team plus one Default (#5258).

A ticket behaviour is where and how a case's ticket is opened and synced: the
ticketing integration and its project (a Jira project key, a ServiceNow assignment
group, or a GitHub repository), and the behaviour of the ticket (``sync``: record
type, labels, priority by severity, project fields by severity, default assignee,
status and resolution mappings, re-test on done, reopen, due date from the SLA, the
daily cap) with the ticket eligibility (devices seen within, owner account enabled,
managed devices only, remediation steps required). The fields of ``sync`` are those of
``services/organization/profile.TicketingSync``.

One row per organization is the Default (``is_default``, no owning team): seeded at
install, never deleted, empty until an integration is set (an empty Default opens no
ticket). Every other row belongs to one team (``owner_group_id``), one row per team.
A case's ticket follows the behaviour of its owning team, else the Default
(``services/ctem_ticket_behaviors.py``).
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from app.core.database import Base
from sqlalchemy import (Boolean, CheckConstraint, DateTime, ForeignKey, Index,
                        Integer, String, text)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column


def _now() -> datetime:
    return datetime.now(UTC)


class TicketBehavior(Base):
    __tablename__ = "ticket_behaviors"
    __table_args__ = (
        # Exactly one Default per organization.
        Index(
            "uq_ticket_behaviors_default",
            "organization_id",
            unique=True,
            postgresql_where=text("is_default"),
        ),
        # One behaviour per team.
        Index(
            "uq_ticket_behaviors_team",
            "organization_id",
            "owner_group_id",
            unique=True,
            postgresql_where=text("owner_group_id IS NOT NULL"),
        ),
        # The Default has no team; every other behaviour has one.
        CheckConstraint("is_default = (owner_group_id IS NULL)", name="ck_ticket_behaviors_default_has_no_team"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE", name="fk_ticket_behaviors_organization_id"),
        nullable=False,
    )
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    owner_group_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("groups.id", ondelete="CASCADE", name="fk_ticket_behaviors_owner_group_id"),
        nullable=True,
    )
    #: The ticket correlation suffix of this behaviour's tickets (``xtm-ctem-<case16>-<slug>``); the Default has none.
    slug: Mapped[str] = mapped_column(String(48), nullable=False, default="", server_default="")
    #: The name a team behaviour is shown with; the Default is shown as "Default".
    name: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    integration: Mapped[str] = mapped_column(String(100), nullable=False, default="", server_default="")
    project: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: GitHub only: ``fixed`` files on ``repository``; ``finding`` on the repository the case's finding is on.
    repository_mode: Mapped[str] = mapped_column(String(10), nullable=False, default="fixed", server_default="fixed")
    repository: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: The ticket behaviour and eligibility (``TicketingSync`` fields).
    sync: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )
