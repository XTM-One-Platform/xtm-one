# SPDX-License-Identifier: Apache-2.0

"""OrganizationProfileRecord model - the organization profile every agent reads.

One row per organization (sector, regions, primary assets, software, PIRs,
risk appetite, ROI rate, ticketing target: the contract of
``dev-docs/ctem-fleets.md`` section 6, validated by
``services/organization/profile.py``), edited in place (#5187). ``revision``
rises by one on every save; a save that names the revision it read is refused
(409) when another save came in between. Each save is written to the audit
log with its author and the fields it changed: the profile keeps no copy of
its earlier states (the version history and the drafts were removed with
#5187).
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from app.core.database import Base
from sqlalchemy import (Boolean, CheckConstraint, DateTime, ForeignKey, Index,
                        Integer, String, text)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

#: Who wrote the profile last: the admin form, the API (an agent, a script) or an import from a platform.
ORGANIZATION_CONTEXT_SOURCES: tuple[str, ...] = ("form", "api", "import")


class OrganizationProfileRecord(Base):
    __tablename__ = "organization_profiles"
    __table_args__ = (
        CheckConstraint("source IN ('form', 'api', 'import')", name="ck_organization_profiles_source_valid"),
        Index("uq_organization_profiles_organization_id", "organization_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: The organization this profile describes (the primary or a tracked one); one row each.
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE", name="fk_organization_profiles_organization_id"),
        nullable=False,
    )
    #: 1 at the first save, +1 at each save: the optimistic lock of a hand save (#5187).
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    #: The validated profile (``services/organization/profile.OrganizationProfile``).
    profile: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    #: Who wrote the last save.
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="form", server_default=text("'form'"))
    #: Field -> ``{source, basis[, confirmed_at]}``: who set each field and why (#1773), kept across saves.
    sources: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: The author of the last save.
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        server_default=text("now()"),
    )

    @property
    def version(self) -> int:
        """The revision, under the name the readers of the former version rows use (renamed by PR 3 of #5187)."""
        return self.revision

    @property
    def full_profile(self) -> dict[str, Any]:
        """``profile`` with the signals, exposure policy and cases settings of their own tables (#5251 S2c).

        Since #5251 the stored ``profile`` holds the organization's own fields only; the settings
        fields live in ``signals_settings``, ``exposure_policy_settings`` and ``cases_settings``.
        ``services/domain_settings.attach`` reads them onto the row (``current_version`` does it);
        before that, or on a row that was never attached, this is ``profile`` as stored.
        """
        base = dict(self.profile or {})
        held = self.__dict__.get("_domain_settings")
        return {**base, **held} if isinstance(held, dict) and held else base


#: How often a sync runs.
ORGANIZATION_SYNC_FREQUENCIES: tuple[str, ...] = ("hourly", "daily", "weekly")


class OrganizationContextSync(Base):
    """A saved import of one profile section from one platform, run on a schedule (#11913).

    The import of ``services/inventory/platform_import.py`` with its source,
    filters, batch type and removal policy kept, so the scheduler tick runs it
    again. Section ``all`` is the global schedule: it runs every other enabled
    sync in order. A run reads with the token of ``owner_user_id`` (the
    administrator who saved it); a run that cannot read for that reason sets
    ``paused_reason`` and the sync stops until it is saved again.
    """

    __tablename__ = "organization_context_syncs"
    __table_args__ = (
        CheckConstraint(
            "frequency IN ('once', 'hourly', 'daily', 'weekly')", name="ck_organization_context_syncs_frequency_valid"
        ),
        CheckConstraint("direction IN ('inbound', 'outbound')", name="ck_organization_context_syncs_direction_valid"),
        Index("ix_organization_context_syncs_due", "enabled", "next_run_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: A section of the import (assets, asset_groups, software, primary_assets, pirs) or ``all``.
    section: Mapped[str] = mapped_column(String(32), nullable=False)
    #: The platform it reads (empty for ``all``).
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="", server_default=text("''"))
    filters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    batch_type: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default=text("''"))
    #: Remove the rows this source wrote before that it no longer returns: a deletion upstream deletes the
    #: row here (default since #1134; a truncated or failed read removes nothing).
    remove_gone: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    #: The source ids an administrator excluded from this sync (#1134): never imported, removed if present.
    excluded_external_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: ``inbound`` (the platform is the master, its rows are read-only here) or ``outbound`` (the XTM One
    #: list is the master: the rows this sync created on the platform follow it, #1134 S3).
    direction: Mapped[str] = mapped_column(
        String(16), nullable=False, default="inbound", server_default=text("'inbound'")
    )
    #: Outbound: the platform rows this sync created, keyed on the XTM One row (its name, case-folded).
    #: Only these are updated and deleted; the platform's other rows are never touched.
    outbound_ids: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    #: ``once`` (#5308: runs at save, then stays listed with no next run), ``hourly``, ``daily`` or ``weekly``.
    frequency: Mapped[str] = mapped_column(String(16), nullable=False, default="daily")
    #: Hour and minute of the run in ``timezone`` (the hour is ignored hourly).
    hour: Mapped[int] = mapped_column(Integer, nullable=False, default=6, server_default=text("6"))
    minute: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    #: 0 Monday ... 6 Sunday, weekly only.
    weekday: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC", server_default=text("'UTC'"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    #: Why the sync stopped by itself (a missing or revoked token); empty while it runs.
    paused_reason: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default=text("''"))
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The last run: ``{added, updated, removed, version, error}``.
    last_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), server_default=text("now()")
    )
