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
  ``EXPOSURE_FINDINGS_UNUSED_RETENTION_DAYS`` is deleted, unless it is linked
  to an inventory asset (#5204).
- ``asset_id`` is the canonical inventory asset the finding is on (#5204),
  resolved with the inventory identity index (``services/exposure_finding_assets``).
  It carries no foreign key: the canonical store is rewritten by
  delete-and-insert keeping the asset ids (``refresh_clusters``,
  ``rebuild_from_records``), and an ``ON DELETE SET NULL`` would drop every link
  at each rebuild. An id whose asset is gone is read as unlinked and resolved
  again by the hourly pass. ``asset_linked_at`` is when the link was last
  resolved (``None``: never tried); retention never deletes a finding the
  linker has not tried, so a finding on an asset is never deleted before its
  link is known. A linked finding still moves to ``fixed`` as before.
- A secret is kept by its fingerprint, never its value.

``ExposureIntake`` is the intake switch of one integration, stored apart from
``signal_sources.excluded`` (which keeps its routing meaning): an integration
switched off is never read and its deliveries keep nothing. No row: on.
"""

import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSON, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: What a finding is.
FINDING_KINDS: tuple[str, ...] = ("vulnerability", "code_flaw", "secret", "misconfiguration", "exposure")
#: Its state at the source. #6858: ``ignored`` and ``deleted``: its source closed it with no proof of a fix.
#: In the order every findings table sorts and filters them, open first.
FINDING_STATES: tuple[str, ...] = ("open", "ignored", "deleted", "fixed")
#: The states of a finding its source closed that is no remediation.
UNFIXED_STATES: tuple[str, ...] = ("ignored", "deleted")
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
        # #5204: the findings of one asset (the asset and asset group pages), open first, newest sighting first.
        Index("ix_exposure_findings_org_asset", "organization_id", "asset_id", "state", "last_seen_at"),
        # #6146: a CVE-shaped search reads its finding key by equality (the unique key does not lead with it).
        Index("ix_exposure_findings_org_finding_key", "organization_id", "finding_key"),
        # #6303: the newest open sighting of one integration (the Sources intake, ``intake_counts``), one index
        # descent per integration instead of a backward walk of every integration's sightings.
        Index(
            "ix_exposure_findings_org_integration_seen",
            "organization_id",
            "integration_id",
            "state",
            "last_seen_at",
        ),
        # #6303: the findings of a case's signals, by their id at the source (``exposure_findings.of_signals``).
        Index("ix_exposure_findings_org_external", "organization_id", "external_id"),
        # #6859: and by the other issues of a finding several stand behind, the few rows that have any.
        Index(
            "ix_exposure_findings_other_issues",
            "other_issues",
            postgresql_using="gin",
            postgresql_where=text("other_issues IS NOT NULL"),
        ),
        # #6858: and by the issues that left it, to find the finding of one that opens again (``reopen_issues``).
        Index(
            "ix_exposure_findings_ended_issues",
            "ended_issues",
            postgresql_using="gin",
            postgresql_where=text("ended_issues IS NOT NULL"),
        ),
        # #6303: the running versions the open endpoint findings recorded, per asset, answered from the index alone
        # (``ctem_primary_assets._endpoint_finding_versions``).
        Index(
            "ix_exposure_findings_open_versions",
            "organization_id",
            "asset_id",
            postgresql_include=["source_provider", "finding_key", "installed_version"],
            postgresql_where=text("kind = 'vulnerability' AND state = 'open' AND installed_version IS NOT NULL"),
        ),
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
    #: #5293: the affected software as its source names it (Defender's vendor and software, a package name).
    software_vendor: Mapped[str | None] = mapped_column(String(200), nullable=True)
    software_product: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: #5293: a package's ecosystem (``npm``, ``pip``, ``maven``) and Package URL, when its source names them.
    software_ecosystem: Mapped[str | None] = mapped_column(String(50), nullable=True)
    software_purl: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: #5230: the CWE ids the source names (``CWE-89``), at most ``exposure_findings.CWES_MAX``; null: none read yet.
    cwes: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    state: Mapped[str] = mapped_column(String(10), nullable=False, default="open")
    title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: #5245: what the finding is, its asset aside (``services/exposure_findings.main_value``), written with the
    #: row: the Finding column of every findings table sorts and searches on it.
    main_value: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: #5951: what the finding is, in its source's words (a rule's, an advisory's or a CVE's description); null:
    #: the source gave none. Pushed to OpenCRQ when its manifest takes ``description``.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_link: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    #: The finding's id at its source (the reader's ``external_id``). #6859: of its lead issue, when several stand
    #: behind it.
    external_id: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: #6859: the other open issues of its source behind it, issue id -> its facts (``exposure_finding_issues``);
    #: null: one issue only.
    other_issues: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    #: #6858: the issues that left it, issue id -> the state they ended in; null: none.
    ended_issues: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    #: A secret's fingerprint (sha256 of what the source names it by), never its value.
    secret_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The asset's names and identity keys as the source gave them.
    identity_keys: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    asset_quality: Mapped[str] = mapped_column(String(10), nullable=False, default="weak")
    #: The CTEM trigger path the reader would route it to.
    trigger_path: Mapped[str | None] = mapped_column(String(30), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    #: #6867: when its source last listed it open, for a source that says apart when it last detected it
    #: (``last_seen_at``): the retention keeps it on either. Null: its source gives no date of its own.
    listed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When it left the open state, whatever it ended in.
    fixed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: #6632: since when its source no longer lists it with no proof of a fix (``exposure_finding_holds``): the state
    #: stays ``open``. Null: listed at the last read, or fixed.
    held_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: #6632: on a held finding, the device's last contact; null when the source gives no usable date.
    silent_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: #6632: on a held finding, the first data of a device back from silence that its source has not assessed yet.
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The last time a path routed it or a destination took it; null: never used.
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: #5204: the canonical inventory asset it is on (``organization_assets.id``, no foreign key: see above).
    asset_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    #: #5204: when its asset link was last resolved; null: never tried (retention then keeps it).
    asset_linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class ExposureFindingCount(Base):
    """#6248: the findings counted per organization, metric, UTC day, kind, provider and integration.

    Kept exact on write by row triggers on ``exposure_findings`` (``services/exposure_finding_counts``), so the
    by-day chart and the Sources intake read a handful of rows instead of grouping the findings per page load.
    No foreign key: an organization deleted takes its findings with it, and their triggers leave zero rows here.
    """

    __tablename__ = "exposure_finding_counts"

    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    #: ``first_seen`` (every finding, on its first sighting's day) or ``open_seen`` (open, on its last sighting's).
    metric: Mapped[str] = mapped_column(String(12), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), primary_key=True)
    source_provider: Mapped[str] = mapped_column(String(40), primary_key=True)
    integration_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    findings: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: ``first_seen``: those of them no longer open.
    closed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: ``open_seen``: the latest sighting counted on that day.
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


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
