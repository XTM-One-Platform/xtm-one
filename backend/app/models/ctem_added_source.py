# SPDX-License-Identifier: Apache-2.0

"""Signal sources a person added: the single list of what feeds the CTEM signals (#4686, S1c refinement).

Connecting an integration (Integrations page) and adding it as a signal source are
two acts. A row here is one added source:

- one row per ``(organization_id, provider, integration_id)``;
- ``integration_id`` is an integration id (lower-case), ``oauth_default`` for the
  provider's OAuth default app, a custom webhook source id when ``provider`` is
  ``webhook``, or ``""`` for a provider that needs no integration (XTM One's own
  inventory evaluation);
- ``paused`` true: intake off, its routes and destinations kept;
- ``origin`` says who wrote it: ``person`` (the Sources tab), or ``migration``
  (the integrations that fed a path before #4686, written once at upgrade).

Removing a source deletes its row and its routes (``ctem_signal_routes``).
``services/ctem_added_sources`` reads and writes them.
"""

import uuid
from datetime import UTC, datetime

from app.core.database import Base
from sqlalchemy import (Boolean, CheckConstraint, DateTime, ForeignKey, String,
                        UniqueConstraint)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

#: Who wrote an added source.
ADDED_SOURCE_ORIGINS: tuple[str, ...] = ("person", "migration")


def _now() -> datetime:
    return datetime.now(UTC)


class CtemAddedSource(Base):
    __tablename__ = "ctem_added_sources"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "provider", "integration_id", name="uq_ctem_added_sources_provider_integration"
        ),
        CheckConstraint("origin IN ('person', 'migration')", name="ck_ctem_added_sources_origin_valid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    integration_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    origin: Mapped[str] = mapped_column(String(20), nullable=False, default="person")
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
