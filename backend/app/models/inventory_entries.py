# SPDX-License-Identifier: Apache-2.0

"""The inventory lists an organization types: primary assets, software rows and shipped products (#5251 S4b).

Before #5251 these lists were fields of the organization profile JSON
(``organization_profiles.profile``: ``primary_assets``, ``software``,
``shipped_products``). They belong to the inventory: each entry is one row of
``inventory_entries``, its ``kind`` naming the list, its ``position`` the order
the list keeps, its ``data`` the validated row as the profile model dumps it
(``services/organization_context.PrimaryAsset``, ``SoftwareEntry``,
``ShippedProduct``) and ``name`` its name or product, for a lookup by name.

The read and write helpers live in ``services/inventory_entries.py``.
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


class InventoryEntry(Base):
    __tablename__ = "inventory_entries"
    __table_args__ = (
        Index("uq_inventory_entries_position", "organization_id", "kind", "position", unique=True),
        Index("ix_inventory_entries_name", "organization_id", "kind", "name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE", name="fk_inventory_entries_organization_id"),
        nullable=False,
    )
    #: ``primary_asset``, ``software`` or ``shipped_product``.
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The entry's place in its list, from 1.
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The primary asset's name, else the product (at most 200 characters).
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )
