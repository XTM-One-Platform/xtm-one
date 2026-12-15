# SPDX-License-Identifier: Apache-2.0

"""Explicit signal routes: which source feeds which CTEM trigger path (#4686, distribution S1c).

Before #4686 every connected source fed every path it could, and an administrator
took sources off (``signal_sources.excluded``, ``included`` for the sources off by
default, ``excluded_integrations``). A route inverts that: a source feeds a path
only when a person routed it there.

- One row per ``(organization_id, trigger_path, source_key, integration_id)``.
- ``source_key`` is ``provider:kind`` or ``provider:kind:name``
  (``services/ctem_signal_sources.source_key``).
- ``integration_id`` is one integration id, ``oauth_default`` for the provider's
  OAuth default app, or ``""``: every integration of the source.
- ``origin`` says who wrote it: ``person`` (the configuration pages), or
  ``migration`` (the routes effective before #4686, written once at upgrade).

``services/ctem_signal_routes`` reads and writes them.
"""

import uuid
from datetime import UTC, datetime

from app.core.database import Base
from sqlalchemy import (CheckConstraint, DateTime, ForeignKey, Index, String,
                        UniqueConstraint)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

#: Who wrote a route.
ROUTE_ORIGINS: tuple[str, ...] = ("person", "migration")
#: The ``integration_id`` of a route that covers every integration of its source.
ALL_INTEGRATIONS = ""


def _now() -> datetime:
    return datetime.now(UTC)


class CtemSignalRoute(Base):
    __tablename__ = "ctem_signal_routes"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "trigger_path",
            "source_key",
            "integration_id",
            name="uq_ctem_signal_routes_path_source_integration",
        ),
        CheckConstraint("origin IN ('person', 'migration')", name="ck_ctem_signal_routes_origin_valid"),
        Index("ix_ctem_signal_routes_org_source", "organization_id", "source_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    trigger_path: Mapped[str] = mapped_column(String(30), nullable=False)
    source_key: Mapped[str] = mapped_column(String(140), nullable=False)
    integration_id: Mapped[str] = mapped_column(String(64), nullable=False, default=ALL_INTEGRATIONS)
    origin: Mapped[str] = mapped_column(String(20), nullable=False, default="person")
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
