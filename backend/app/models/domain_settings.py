# SPDX-License-Identifier: Apache-2.0

"""The settings of the signals, the exposure policy and the cases, one row per organization each (#5251).

Before #5251 these settings were fields of the organization profile JSON
(``organization_profiles.profile``), next to the organization's own identity.
They are three domains of their own, each stored in its table:

- ``signals_settings``: which sources feed the signals and how the outside lens runs
  (``signal_sources``, ``attack_surface``, ``evidence_health``, ``owned_domains``,
  ``address_ranges``, ``asset_identity``);
- ``exposure_policy_settings``: how an exposure is prioritized and validated
  (``prioritization_policy``, ``validation_sample_groups``,
  ``validation_reachability_controls``, ``posture_target``);
- ``cases_settings``: how the cases are scored, recomputed, owned and ticketed
  (``case_attention``, ``cases_recompute``, ``case_default_owner``,
  ``case_decision_fallback``, ``ticketing``).

Each row holds the validated fields of its domain in ``settings`` (the field names
of ``services/domain_settings.py``), a ``revision`` that rises by one on every save
(the optimistic lock of a hand save, as the profile's), and the author of the last
save. The field lists and the read and write helpers live in
``services/domain_settings.py``.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _now() -> datetime:
    return datetime.now(UTC)


class SignalsSettings(Base):
    __tablename__ = "signals_settings"
    __table_args__ = (Index("uq_signals_settings_organization_id", "organization_id", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE", name="fk_signals_settings_organization_id"),
        nullable=False,
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )


class ExposurePolicySettings(Base):
    __tablename__ = "exposure_policy_settings"
    __table_args__ = (Index("uq_exposure_policy_settings_organization_id", "organization_id", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE", name="fk_exposure_policy_settings_organization_id"),
        nullable=False,
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    #: #7389: when the criticality settings of the policy last changed and the signals held for their scope were not
    #: all decided again yet (``None``: nothing owed; migration h7389policy1).
    signals_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )


class CasesSettings(Base):
    __tablename__ = "cases_settings"
    __table_args__ = (Index("uq_cases_settings_organization_id", "organization_id", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE", name="fk_cases_settings_organization_id"),
        nullable=False,
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )


#: The table of each settings domain, by the domain's name in ``services/domain_settings.py``.
DOMAIN_SETTINGS_MODELS: dict[str, type[Base]] = {
    "signals": SignalsSettings,
    "exposure_policy": ExposurePolicySettings,
    "cases": CasesSettings,
}
