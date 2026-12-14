# SPDX-License-Identifier: Apache-2.0

"""BuiltinAssignmentOverride - the operator's settings on one seeded assignment (#5350).

A built-in assignment is a seeded row the boot rewrites from ``BUILTIN_ASSIGNMENTS``
(``seed.seed_builtin_assignments``). Its execution settings are deployment-specific
(concurrency, iteration and time budgets, wait budget), so the operator's value is kept
HERE, apart from the seeded row, keyed like the seed's upsert (built-in agent slug +
assignment name), and laid over the row by the seed after every rewrite
(``services.builtin_overrides.apply_assignment_override``). One row per seeded
assignment; ``overrides`` holds only the fields the operator set
(``services.builtin_overrides.ASSIGNMENT_OVERRIDE_FIELDS`` and the trigger keys of
``TRIGGER_OVERRIDE_KEYS``). An instance is one organization, so the key carries no
organization id.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class BuiltinAssignmentOverride(Base):
    __tablename__ = "builtin_assignment_overrides"
    __table_args__ = (UniqueConstraint("agent_slug", "assignment_name", name="uq_builtin_assignment_overrides_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: The built-in agent's slug and the seeded assignment's name: the seed's upsert key.
    agent_slug: Mapped[str] = mapped_column(String(255), nullable=False)
    assignment_name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Field -> operator value, only the fields set (absent = the seeded value).
    overrides: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: Who wrote it last: no foreign key, so a deleted user never takes the override with it.
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
