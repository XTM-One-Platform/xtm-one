# SPDX-License-Identifier: Apache-2.0

"""Exposure findings: what each source read, kept apart from the CTEM routing (#4642, distribution S1a).

A reader (a scanner export, an EDR, a code or cloud security read, a webhook
delivery) writes each finding here first, then the CTEM path routing decides
whether it also becomes a signal. A source on no trigger path keeps its
findings, so they can be distributed (#4639) without opening a CTEM case.

- One row per ``(organization_id, source_provider, integration_id, asset_key,
  finding_key)``: the same finding read again moves ``last_seen_at``.
- ``finding_key`` is the CVE, else the scanner's check id, else the code rule
  and location (``services/exposure_findings.finding_key``).
- ``state`` is ``open`` or ``fixed``: only a read that covered the asset whole
  marks a finding it no longer lists fixed; a cut read closes nothing.
- ``last_used_at`` moves when a path routed the finding (or, from S2, a
  destination took it); a finding unused for
  ``EXPOSURE_FINDINGS_UNUSED_RETENTION_DAYS`` is deleted.
- A secret is kept by its fingerprint, never its value.

``ExposureIntake`` is the intake switch of one integration, stored apart from
``signal_sources.excluded`` (which keeps its routing meaning): an integration
switched off is never read and its deliveries keep nothing. No row: on.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: What a finding is.
FINDING_KINDS: tuple[str, ...] = ("vulnerability", "code_flaw", "secret", "misconfiguration", "exposure")
#: Its state at the source.
FINDING_STATES: tuple[str, ...] = ("open", "fixed")
#: How well its asset resolves: a stable identity key, or a name only.
ASSET_QUALITIES: tuple[str, ...] = ("stable", "weak")


def _now() -> datetime:
    return datetime.now(UTC)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ExposureFinding(Base):
    __tablename__ = "exposure_findings"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "source_provider",
            "integration_id",
            "asset_key",
            "finding_key",
            name="uq_exposure_findings_source_asset_finding",
        ),
        CheckConstraint(_in("kind", FINDING_KINDS), name="ck_exposure_findings_kind_valid"),
        CheckConstraint(_in("state", FINDING_STATES), name="ck_exposure_findings_state_valid"),
        CheckConstraint(_in("asset_quality", ASSET_QUALITIES), name="ck_exposure_findings_asset_quality_valid"),
        # The read API's order (newest sighting first) and its state and source filters.
        Index("ix_exposure_findings_org_last_seen", "organization_id", "last_seen_at", "id"),
        Index("ix_exposure_findings_org_source", "organization_id", "source_provider", "state"),
        # The retention pass: the findings no path and no destination used lately.
        Index("ix_exposure_findings_last_used", "last_used_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    source_provider: Mapped[str] = mapped_column(String(40), nullable=False)
    #: ``sync``, ``listener``, ``pir_playbook``... (``ctem_signal_sources.SOURCE_KINDS``).
    source_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    #: The integration that read it; empty when the reader does not name one.
    integration_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: The asset as the reader keys it (scanner asset id, project, device id).
    asset_key: Mapped[str] = mapped_column(String(300), nullable=False)
    finding_key: Mapped[str] = mapped_column(String(300), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    severity: Mapped[str | None] = mapped_column(String(20), nullable=True)
    cvss: Mapped[float | None] = mapped_column(Float, nullable=True)
    epss: Mapped[float | None] = mapped_column(Float, nullable=True)
    kev: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    fix_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    installed_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    fixed_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    state: Mapped[str] = mapped_column(String(10), nullable=False, default="open")
    title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    source_link: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    #: The finding's id at its source (the reader's ``external_id``).
    external_id: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: A secret's fingerprint (sha256 of what the source names it by), never its value.
    secret_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The asset's names and identity keys as the source gave them.
    identity_keys: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    asset_quality: Mapped[str] = mapped_column(String(10), nullable=False, default="weak")
    #: The CTEM trigger path the reader would route it to.
    trigger_path: Mapped[str | None] = mapped_column(String(30), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    fixed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The last time a path routed it or a destination took it; null: never used.
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class ExposureIntake(Base):
    """The intake switch of one integration (#4642): off, it is never read and keeps nothing. No row: on."""

    __tablename__ = "exposure_intake"
    __table_args__ = (UniqueConstraint("integration_id", name="uq_exposure_intake_integration"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    integration_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("integrations.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    changed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
