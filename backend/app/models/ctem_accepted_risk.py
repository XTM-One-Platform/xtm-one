# SPDX-License-Identifier: Apache-2.0

"""The accepted-risk ledger (#6744): one row is one risk a person accepted, on a case or entered directly.

Read and written through ``services/ctem/risks/accepted_risks.py`` alone.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

ORIGIN_CASE = "case"
ORIGIN_DIRECT = "direct"

#: How it was accepted: a decision card, the case page, several cases at once, an agent applying a person's answer,
#: entered directly, moved from the exposure policy.
VIA_CARD, VIA_CASE, VIA_BULK, VIA_AGENT, VIA_DIRECT, VIA_POLICY = "card", "case", "bulk", "agent", "direct", "policy"
#: Whose words the reason is: the person's own, the text a card proposed and the person confirmed, or the platform's
#: sentence when no reason was given.
REASON_PERSON, REASON_CARD, REASON_NONE = "person", "card", "none"


def _now() -> datetime:
    return datetime.now(UTC)


class CtemAcceptedRisk(Base):
    __tablename__ = "ctem_accepted_risks"
    __table_args__ = (
        CheckConstraint("origin IN ('case', 'direct')", name="ck_ctem_accepted_risks_origin_valid"),
        Index("ix_ctem_accepted_risks_org_expires", "organization_id", "expires_at"),
        Index("ix_ctem_accepted_risks_case", "case_id"),
        # One acceptance at a time on a case: two writers of one case never leave two.
        Index(
            "uq_ctem_accepted_risks_case_active",
            "case_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL AND case_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    vertical: Mapped[str] = mapped_column(String(20), nullable=False, default="cyber", server_default="cyber")
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    #: The case it was accepted on. The entry outlives it: ``None`` once the case is merged away or deleted.
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ctem_cases.id", ondelete="SET NULL"), nullable=True
    )
    #: The case title, or what was accepted as the person wrote it.
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    #: The fix keys the case held when the risk was accepted.
    keys: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    #: What is accepted and where, one row per group of devices (``ctem_accepted_risks.Item``).
    covers: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: ``{kev, pir, cvss, epss}`` known when it was accepted: a signal that brings more is decided again.
    #: ``None``: accepted until its end date whatever comes.
    facts: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    owner_group_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("groups.id", ondelete="SET NULL"), nullable=True
    )
    #: The owner as written, for an entry that names no account.
    owner_name: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: Who decided, and when; ``None`` when it is not known, never the owner instead.
    accepted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: ``VIA_*``; ``None`` when it is not known.
    accepted_via: Mapped[str | None] = mapped_column(String(10), nullable=True)
    #: The decision card a person answered.
    decision_item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    #: ``REASON_*``; ``None`` when it is not known.
    reason_source: Mapped[str | None] = mapped_column(String(10), nullable=True)
    reason: Mapped[str] = mapped_column(String(2000), nullable=False, default="", server_default="")
    #: What the entry leaves out because the history could not establish it (``ctem_accepted_risk_fill``), for a
    #: person to confirm: ``[{code, ...}]``.
    to_confirm: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: ``None``: a person said it has no end date.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Set when it ended before its date.
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: ``[{at, actor, change, reason, before, after}]``, oldest first; ``change`` created, edited or ended.
    history: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: From when the signals this entry held go back to the scope gate: its end date, or now once it is ended or
    #: narrowed, then its end date again. ``None`` when nothing is left to read (``ctem_settled_recheck``).
    recheck_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )
