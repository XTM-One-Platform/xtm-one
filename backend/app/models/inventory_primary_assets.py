# SPDX-License-Identifier: Apache-2.0

"""Primary assets as inventory entities: one record per source, one merged primary asset (#5263).

A primary asset is what the business cannot lose (a business service, a data set, a
process). Like an asset (``models/organization_asset_record.py`` per source,
``models/organization_asset.py`` merged), it is kept as:

- :class:`InventoryPrimaryAssetRecord`: what ONE source says about it. ``source`` is
  ``manual`` (typed in XTM One), ``csv``, ``api``, ``agent:<id>`` or a module
  (``opencrq`` today; any module can be added as a source later); ``external_id`` is
  the id the source gives it (empty for a typed row); ``sync_id`` the sync that last
  wrote it (empty: typed, a one-off import or an agent). ``fields`` holds the row as
  that source states it (business service, owner, criticality, asset names).
- :class:`InventoryPrimaryAsset`: the merged primary asset, one per name within an
  organization (``name_key``, case-folded), with a stable ``id`` and the ``sources``
  its records come from. The merge rule is ``services/inventory/primary_assets.py``.

No field is specific to a source: OpenCRQ is identified by ``source`` = ``opencrq`` and
``external_id`` alone. ``organization_primary_asset_links`` keeps addressing a primary
asset by ``name_key``, which this table keeps stable.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _now() -> datetime:
    return datetime.now(UTC)


def _org_fk(table: str) -> ForeignKey:
    return ForeignKey("organizations.id", ondelete="CASCADE", name=f"fk_{table}_organization_id")


class InventoryPrimaryAsset(Base):
    """One merged primary asset of an organization (see the module docstring)."""

    __tablename__ = "inventory_primary_assets"
    __table_args__ = (
        Index("uq_inventory_primary_assets_name", "organization_id", "name_key", unique=True),
        Index("ix_inventory_primary_assets_position", "organization_id", "position"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), _org_fk("inventory_primary_assets"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    #: ``name`` stripped and case-folded: the key the links (``organization_primary_asset_links``) address.
    name_key: Mapped[str] = mapped_column(String(200), nullable=False)
    business_service: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    owner: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: ``low``, ``medium``, ``high`` or ``critical``.
    criticality: Mapped[str] = mapped_column(String(20), nullable=False, default="high", server_default="high")
    #: The assets or asset groups (by name) this primary asset runs on.
    asset_names: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: The sources of its records, in their first-seen order (``manual``, ``opencrq``...).
    sources: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    #: Its place in the organization's list, from 1 (the order a person typed or a source listed).
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )


class InventoryPrimaryAssetRecord(Base):
    """What one source says about one primary asset (see the module docstring)."""

    __tablename__ = "inventory_primary_asset_records"
    __table_args__ = (
        Index(
            "uq_inventory_primary_asset_records_source",
            "organization_id",
            "primary_asset_id",
            "source",
            "external_id",
            unique=True,
        ),
        Index("ix_inventory_primary_asset_records_external", "organization_id", "source", "external_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), _org_fk("inventory_primary_asset_records"), nullable=False
    )
    primary_asset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "inventory_primary_assets.id",
            ondelete="CASCADE",
            name="fk_inventory_primary_asset_records_primary_asset_id",
        ),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(80), nullable=False, default="manual", server_default="manual")
    #: The id the source gives the primary asset (empty for a typed row).
    external_id: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    #: The sync that last wrote the record (empty: typed, a one-off import or an agent).
    sync_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    #: The row as the source states it: name, business_service, owner, criticality, asset_names.
    fields: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )
