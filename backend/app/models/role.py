# SPDX-License-Identifier: Apache-2.0

"""Role and GroupRole models: coarse capabilities carried by groups (#4093).

The same shape as OpenCTI and OpenAEV: a person belongs to groups, a group
carries roles, a role carries capabilities. A person's capabilities are the
union of the roles of their groups; a person in no group carrying a role gets
the platform default role (the row with ``platform_default`` true). An
administrator holds every capability whatever their groups.

Two built-in roles, found by ``builtin_key`` and never deleted:
``administrator`` (every capability) and ``default`` (exactly what a
non-administrator could do before roles existed). The one reader is
``services/capabilities.py``.
"""

import uuid
from datetime import UTC, datetime

from app.core.database import Base
from sqlalchemy import (Boolean, DateTime, ForeignKey, Index, String, Text,
                        UniqueConstraint, text)
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import expression


class Role(Base):
    """A named set of capabilities an administrator gives to groups."""

    __tablename__ = "roles"
    __table_args__ = (
        # At most one platform default role.
        Index(
            "uq_roles_platform_default",
            "platform_default",
            unique=True,
            postgresql_where=text("platform_default"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Capability names (``services/capabilities.CAPABILITIES``); unknown names are
    #: refused at the write and ignored at the read.
    capabilities: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    #: ``administrator`` or ``default`` on a built-in role, NULL on a custom one.
    builtin_key: Mapped[str | None] = mapped_column(String(40), nullable=True, unique=True)
    #: The role of a person in no group that carries a role.
    platform_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=expression.false()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class GroupRole(Base):
    """A role a group carries for its members."""

    __tablename__ = "group_roles"
    __table_args__ = (UniqueConstraint("group_id", "role_id", name="uq_group_roles_group_role"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("groups.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("roles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
