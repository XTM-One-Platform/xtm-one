# SPDX-License-Identifier: Apache-2.0

"""The asset records of the organization context: the source of truth of the Inventory (#1543).

Until #1543 the assets and asset groups lived as two lists inside the profile
JSON (``assets_exposure`` capped at 5,000 rows, ``asset_groups``), and every
write copied the whole profile and rebuilt the canonical store. These tables
hold them row by row, so an organization can hold a million assets and a
write touches the rows it names:

- ``organization_asset_records``: one record from one source (a person, a CSV,
  an API, a sync: Intune, Defender, OpenAEV, OpenCTI...), unique per
  organization on ``(source, external_id)``. A hand row gets a generated
  ``external_id``. ``asset_id`` names the canonical asset
  (``organization_assets``) the identity engine put it in.
- ``organization_asset_identifiers``: the normalised identity keys of a record
  (serial, device id, MAC, FQDN, hostname, cloud resource id, IP), indexed, so
  the incremental matcher finds the records sharing a key without reading the
  others.
- ``organization_asset_groups`` and ``organization_asset_group_members``: the
  groups and which records join them.
- ``organization_primary_asset_links``: a primary asset (a profile row, a short
  list) linked to an asset record or a group.
- ``organization_asset_changes``: one row per write (create, update, delete,
  restore, import), who, when, from where, and the row before and after: the
  audit trail and what a restore replays.
- ``organization_asset_removals``: the records removed because no source had seen
  their asset for too long, until their source sees it again (#7459).

Design: ``dev-docs/asset-model.md`` section 10.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _now() -> datetime:
    return datetime.now(UTC)


def _org_fk() -> Any:
    return ForeignKey("organizations.id", ondelete="CASCADE")


class OrganizationAssetRecord(Base):
    """One record of one asset from one source; its fields are the ``AssetEntry`` of the profile."""

    __tablename__ = "organization_asset_records"
    __table_args__ = (
        UniqueConstraint("organization_id", "source", "external_id", name="uq_organization_asset_records_ref"),
        Index("ix_organization_asset_records_org_name", "organization_id", "name_key", "id"),
        Index("ix_organization_asset_records_org_sync", "organization_id", "sync_id"),
        Index("ix_organization_asset_records_asset", "asset_id"),
        Index("ix_organization_asset_records_org_group", "organization_id", "group_key"),
        Index("ix_organization_asset_records_org_category", "organization_id", "category", "criticality"),
        # #7355: the records a person just changed, read every cycle by the held recheck (migration h7355heldlvl1).
        Index(
            "ix_organization_asset_records_signals_due",
            "signals_due_at",
            postgresql_where=text("signals_due_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _org_fk(), nullable=False)
    source: Mapped[str] = mapped_column(String(80), nullable=False, default="manual")
    external_id: Mapped[str] = mapped_column(String(200), nullable=False)
    #: The sync that last wrote the record (empty: typed, a one-off import or an agent).
    sync_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    #: The canonical asset the identity engine put the record in (``None`` until matched).
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organization_assets.id", ondelete="SET NULL"), nullable=True
    )
    #: The columns the list, the facets and the filters read, copied from ``fields``.
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    name_key: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="generic_asset")
    criticality: Mapped[str] = mapped_column(String(20), nullable=False, default="unknown")
    environment: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    internet_facing: Mapped[str] = mapped_column(String(10), nullable=False, default="unknown")
    #: The record's asset owner (#5583: ``fields.asset_owner``), never a device user. The column keeps its name
    #: ``owner`` while a release still writes it (expand and contract, migrations-safety rule 2).
    asset_owner: Mapped[str] = mapped_column("owner", String(200), nullable=False, default="", server_default="")
    #: The group's name, lower-cased (empty: no group).
    group_key: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: The whole ``AssetEntry`` value but ``source``, ``external_id`` and ``sync_id`` (``software`` included).
    fields: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: #6723: when a complete read of the sync that wrote the record first came back without it (``None``: returned).
    #: Kept on the record, so it outlives a rebuild or a merge of its asset; it never settles anything by itself.
    missing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: #7355: when a person last changed what the scope gate reads the record's level from (its criticality, group or
    #: tags) and the signals held on it were not all decided again yet (``None``: nothing owed).
    signals_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Raised by every write: ``If-Match`` on a row write answers 409 when it moved.
    row_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_by: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )


class OrganizationAssetIdentifier(Base):
    """One normalised identity key of a record (``organization_asset_identity.normalize_identifier``)."""

    __tablename__ = "organization_asset_identifiers"
    __table_args__ = (
        Index("ix_organization_asset_identifiers_key", "organization_id", "kind", "value"),
        Index("ix_organization_asset_identifiers_record", "record_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _org_fk(), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organization_asset_records.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    value: Mapped[str] = mapped_column(String(300), nullable=False)


class OrganizationAssetGroup(Base):
    """A group of assets (OpenAEV's static asset group); the ``AssetGroupEntry`` of the profile."""

    __tablename__ = "organization_asset_groups"
    __table_args__ = (
        UniqueConstraint("organization_id", "source", "external_id", name="uq_organization_asset_groups_ref"),
        Index("ix_organization_asset_groups_org_name", "organization_id", "name_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _org_fk(), nullable=False)
    source: Mapped[str] = mapped_column(String(80), nullable=False, default="manual")
    external_id: Mapped[str] = mapped_column(String(200), nullable=False)
    sync_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    name_key: Mapped[str] = mapped_column(String(200), nullable=False)
    #: The whole ``AssetGroupEntry`` value but ``source``, ``external_id`` and ``sync_id``.
    fields: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    row_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    #: Members the group's source named that no record of the inventory holds (#1556): counted, never dropped.
    unresolved_members: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    #: When the group's source last answered its whole member list (``None``: never read).
    members_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )


class OrganizationAssetGroupMember(Base):
    """A record in a group, many to many, with who says so (a person, a group sync, the record's ``group``).

    Keyed on the source record, not the canonical asset: a record keeps its
    memberships when the identity engine moves it to another asset, and the
    group's assets are the distinct ``asset_id`` of its records. The primary
    key ``(group_id, record_id)`` serves the per-group member count and the
    per-group keyset member list; ``(record_id)`` the groups of one record.
    """

    __tablename__ = "organization_asset_group_members"
    __table_args__ = (
        Index("ix_organization_asset_group_members_record", "record_id"),
        Index("ix_organization_asset_group_members_sync", "group_id", "sync_id"),
    )

    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organization_asset_groups.id", ondelete="CASCADE"), primary_key=True
    )
    record_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organization_asset_records.id", ondelete="CASCADE"), primary_key=True
    )
    #: Who put the record in the group: ``record`` (its ``group`` field), ``manual``, or a group source.
    source: Mapped[str] = mapped_column(String(80), nullable=False, default="record", server_default="record")
    #: The sync that last wrote the membership (empty: not a sync).
    sync_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )


class OrganizationPrimaryAssetLink(Base):
    """A primary asset (primary asset, by its name, lower-cased) a record or a group supports.

    Since #1591 a link carries where it comes from (``source``: ``manual``,
    ``opencrq`` or ``rule``), the OpenCRQ link it mirrors (``external_id``),
    the roles the supporting asset plays (OpenCRQ ``link-roles.ts``), the
    security needs it inherits from them, and ``via`` (the supporting asset a
    ``depends_on`` chain goes through). A ``removed`` row is a person's
    removal of a synced link: the sync never adds it back (a manual link or
    removal wins over the sync).
    """

    __tablename__ = "organization_primary_asset_links"
    __table_args__ = (
        Index("ix_organization_primary_asset_links_jewel", "organization_id", "primary_asset_key"),
        Index("ix_organization_primary_asset_links_record", "record_id"),
        Index("ix_organization_primary_asset_links_group", "group_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _org_fk(), nullable=False)
    primary_asset_key: Mapped[str] = mapped_column(String(200), nullable=False)
    record_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organization_asset_records.id", ondelete="CASCADE"), nullable=True
    )
    group_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organization_asset_groups.id", ondelete="CASCADE"), nullable=True
    )
    source: Mapped[str] = mapped_column(String(80), nullable=False, default="manual", server_default="manual")
    #: The OpenCRQ ``support_to_primary`` link id a synced link mirrors (empty: not synced).
    external_id: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: The roles of the supporting asset (``stores``, ``processes``...); empty on a manual link.
    roles: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    #: Security need -> ``full`` / ``lower`` / ``none``: what the roles make the record inherit.
    inherited_needs: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    #: The supporting asset a ``depends_on`` chain goes through (empty: a direct link).
    via: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: A person removed this synced link: kept as a tombstone, the sync never adds it back.
    removed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )


class OrganizationAssetImport(Base):
    """When an organization's profile rows (``assets_exposure``, ``asset_groups``) moved into the records.

    The migration creates the tables and moves nothing (no unbounded backfill):
    the first touch of an organization imports its rows under the organization's
    advisory lock and writes this row, so the import runs once.
    """

    __tablename__ = "organization_asset_imports"

    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _org_fk(), primary_key=True)
    #: The profile version the rows were read from (0: no profile).
    profile_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )


class OrganizationAssetRemoval(Base):
    """A record removed because no source had seen its asset for too long (#7459, ``inventory/asset_retention.py``).

    Its source may still list it: while ``blocks`` holds, a sync writes the record again only with a last seen date
    newer than ``last_seen_at``. The row then goes, and what people had set on the record is given back.
    """

    __tablename__ = "organization_asset_removals"
    __table_args__ = (
        UniqueConstraint("organization_id", "source", "external_id", name="uq_organization_asset_removals_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _org_fk(), nullable=False)
    source: Mapped[str] = mapped_column(String(80), nullable=False)
    external_id: Mapped[str] = mapped_column(String(200), nullable=False)
    #: The sync that wrote the record: only its complete read says the source no longer lists it (empty: any).
    sync_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: The newest last seen date of the whole asset at its removal, whichever source gave it.
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    removed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    #: Whether the record stays out until a newer date (``False``: the settings no longer remove it).
    blocks: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    #: When a complete read of its source first came back without it (``None``: still listed).
    gone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: What people had set on the record (fields, groups, primary asset links, the asset's key); empty: nothing.
    kept: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )


class OrganizationAssetChange(Base):
    """One row write: who, when, from where, and the row before and after (the audit trail, what a restore replays)."""

    __tablename__ = "organization_asset_changes"
    __table_args__ = (
        Index("ix_organization_asset_changes_org_at", "organization_id", "at"),
        Index("ix_organization_asset_changes_entity_at", "entity_id", "at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), _org_fk(), nullable=False)
    #: ``record``, ``group`` or ``link``.
    entity: Mapped[str] = mapped_column(String(10), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    #: ``create``, ``update``, ``delete``, ``restore`` or ``import``.
    op: Mapped[str] = mapped_column(String(10), nullable=False)
    #: ``form``, ``api``, ``agent``, ``import``, ``sync:<id>`` or ``profile``.
    origin: Mapped[str] = mapped_column(String(80), nullable=False, default="", server_default="")
    #: Who wrote it: a user id, ``agent:<id>`` or a sync name.
    actor: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    #: The row before (``None`` on a create) and after (``None`` on a delete); an update keeps the changed fields.
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
