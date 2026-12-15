# SPDX-License-Identifier: Apache-2.0

"""The cryptographic inventories the discovery tools state, stored per asset (#3976, slice 3b).

One row per organization, source and asset ref: the components that source read
on that asset at its last complete read (``ctem_crypto_inventory.CryptoComponent``
as dicts), replaced whole by the next read. The post-quantum readiness roll-up
joins them to the asset's readiness group; the drift rule compares a read with the
row it replaces (a first read is the baseline).

- ``asset_ref``: the asset as the source names it (an FQDN, a host name, an
  address, a cloud resource id kept in its case, ``wiz:<graph id>``).
- ``components``: ``[{source, asset, kind, name, quantum_vulnerable, key_size?,
  protocol?, certificate?, location?}]``, at most ``MAX_COMPONENTS``.

Design: ``dev-docs/ctem-attack-surface.md`` (section "Cryptographic inventories").
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from app.core.database import Base
from sqlalchemy import (DateTime, ForeignKey, Index, String, UniqueConstraint,
                        text)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column


def _now() -> datetime:
    return datetime.now(UTC)


class CtemCryptoInventory(Base):
    __tablename__ = "ctem_crypto_inventories"
    __table_args__ = (
        UniqueConstraint("organization_id", "source", "asset_ref", name="uq_ctem_crypto_inventories_ref"),
        Index("ix_ctem_crypto_inventories_org", "organization_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    #: The source provider (``tenable``, ``wiz``, ``crowdstrike``, ``cloudflare``, ``cbom``).
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    asset_ref: Mapped[str] = mapped_column(String(300), nullable=False)
    components: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    read_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )
