# SPDX-License-Identifier: Apache-2.0

"""The operating system family of the inventory's assets, read once per asset (#6303).

The family is one key of ``organization_assets.fields``, a JSON record PostgreSQL stores compressed and out of
the row: every mention of the column in a statement fetches and unpacks the whole record again. A read that joins
the installations to their asset and names the family there does it once per installation, tens of thousands of
times for one product on a large estate, for an answer that has one value per asset. Such a read joins
:func:`asset_platforms` instead.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CTE, FromClause, Select, column, func, select
from sqlalchemy.dialects.postgresql import JSONB

from app.models.organization_asset import OrganizationAsset


def asset_platforms(organization_id: uuid.UUID, asset_ids: Select[Any] | None = None) -> CTE:
    """``id`` and ``platform`` (the ``os_family`` as stored, ``NULL`` when none) of each asset of the organization.

    *asset_ids* bounds it to the assets a subquery names; without it, every asset. ``MATERIALIZED``: joined as a
    plain subquery, the family would be computed again for each row of the join.
    """
    asset = OrganizationAsset
    known = select(asset.id.label("id"), asset.fields["os_family"]["value"].astext.label("platform")).where(
        asset.organization_id == organization_id
    )
    if asset_ids is not None:
        known = known.where(asset.id.in_(asset_ids))
    # No name, which a statement gives once: several of these reads may go as one (#7486).
    return known.cte().prefix_with("MATERIALIZED", dialect="postgresql")


def os_fields() -> FromClause:
    """``os_family`` and ``os_version`` of the ``organization_assets`` row it is joined to, from one unpacking of its record."""
    return (
        func.jsonb_to_record(OrganizationAsset.fields)
        .table_valued(column("os_family", JSONB), column("os_version", JSONB))
        .render_derived(name="os_fields", with_types=True)
    )
