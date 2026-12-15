# SPDX-License-Identifier: Apache-2.0

"""Who owns an asset or an asset group: an XTM One user or group, never text (#5150, slice 1 of #5147).

One row per owned subject of an organization:

- ``subject_kind`` ``asset``: a canonical asset, keyed on its ``canonical_key``
  (``organization_assets.canonical_key``), which survives a rebuild of the asset
  store where the row id does not;
- ``subject_kind`` ``asset_group``: an asset group, keyed on its id.

The owner is ``owner_user_id`` or ``owner_group_id`` (one of them), resolved
at read time: a deleted or deactivated account, or a group with no active
member, is skipped by the reader, never guessed (no foreign key to ``users`` or
``groups``: ``dev-docs/reference/migrations-safety.md`` rule 4).

``origin`` says who set it: ``person`` (a person, through the inventory or the
API) or ``suggestion`` (a sync source or the conversion of a text owner). A
suggestion never replaces a person's owner. A suggestion whose text matches no
user or group keeps the text in ``unresolved`` and no owner, for an
administrator to map; ``dismissed`` is such a suggestion an administrator set aside
(#5393), kept out of the list until its source suggests another text.

Design: ``dev-docs/asset-model.md`` section 4.
"""

import uuid
from datetime import UTC, datetime

from app.core.database import Base
from sqlalchemy import (DateTime, ForeignKey, Index, String, UniqueConstraint,
                        text)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

#: What an owner row is about.
SUBJECT_KINDS: tuple[str, ...] = ("asset", "asset_group")
#: Who set the owner: a person wins over a suggestion, which never replaces it.
ORIGINS: tuple[str, ...] = ("person", "suggestion", "dismissed")


def _now() -> datetime:
    return datetime.now(UTC)


class OrganizationAssetOwner(Base):
    """The owner of one asset or asset group of an organization (a user or a group of the platform)."""

    __tablename__ = "organization_asset_owners"
    __table_args__ = (
        UniqueConstraint("organization_id", "subject_kind", "subject_key", name="uq_organization_asset_owners_subject"),
        Index("ix_organization_asset_owners_org_unresolved", "organization_id", "unresolved"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    #: ``asset`` or ``asset_group`` (:data:`SUBJECT_KINDS`).
    subject_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: An asset's ``canonical_key``, or an asset group's id as text.
    subject_key: Mapped[str] = mapped_column(String(64), nullable=False)
    #: The owning user (``None``: a group owns it, or the owner is unresolved).
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    #: The owning platform group, a team (``None``: a user owns it, or the owner is unresolved).
    owner_group_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    #: ``person``, ``suggestion`` or ``dismissed`` (:data:`ORIGINS`).
    origin: Mapped[str] = mapped_column(String(20), nullable=False, default="person", server_default="person")
    #: Where a suggestion came from: a source (``openaev``, ``servicenow``) or ``text owner`` (the conversion).
    suggested_by: Mapped[str] = mapped_column(String(80), nullable=False, default="", server_default="")
    #: A suggested owner text no user or group matched (empty: resolved, or set by a person).
    unresolved: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    set_by: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now, server_default=text("now()")
    )
