# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the inventory rows of every product of a patch case, read together (#6303).

A patch case reads the inventory under each label of its plan (``ctem_case_versions.patch_read_plan``) and
under each name its scope gate verified. One read per label made the case page wait for as many round trips
in a row as the case has products, twice. Here the labels that share the same row conditions are one
statement over the union of their stored product keys, and its rows are given back to each label by the keys
that label stands for: every label gets the rows its own read answers.

- The labels are grouped by operating system family: a family puts its own conditions on the rows
  (``os_case_rows``), and its assets are read once however many of its releases the case names.
- A label absent from an answer was not read: its caller reads it alone, as it would without this module. That
  is the case of a group whose read failed or reached ``MAX_INVENTORY_JOIN_ROWS``, a cap each label has for itself.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

Rows = list[dict[str, Any]]


@dataclass(frozen=True)
class OsRead:
    """What the grouped read of one operating system label answers."""

    #: The answer of ``ctem_case_versions._read_rows``.
    rows: tuple[list[Any], dict[tuple[str, str, str], set[str]], dict[tuple[str, str, str], list[str]]]
    #: Every asset of the label's family.
    assets: Rows
    #: Asset id -> platform, of the assets running a product of the family.
    platforms: dict[str, str | None]


@dataclass(frozen=True)
class PlanReads:
    """The rows read for the labels of a case, each under the label they answer."""

    newest: dict[str, Rows] = field(default_factory=dict)
    systems: dict[str, OsRead] = field(default_factory=dict)


def by_family(labels: Iterable[str]) -> dict[str | None, list[str]]:
    """*labels* grouped by the operating system family they name, ``None`` for any other product (pure)."""
    from app.services.ctem_case_versions import os_family_of, product_keys

    out: dict[str | None, list[str]] = {}
    for label in dict.fromkeys(labels):
        if product_keys(label):
            out.setdefault(os_family_of(label), []).append(label)
    return out


async def _covered(
    db: AsyncSession, organization_id: uuid.UUID, labels: Iterable[str]
) -> tuple[dict[str, frozenset[str]], tuple[str, ...]]:
    """The stored product keys each label stands for, and their union."""
    from app.services.ctem_case_versions import product_keys, stored_keys_of

    covered = {label: frozenset(await stored_keys_of(db, organization_id, product_keys(label))) for label in labels}
    return covered, tuple(sorted(frozenset().union(*covered.values())))


async def asset_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    labels: Iterable[str],
    *,
    names: list[str] | None = None,
    family: str | None = None,
    case_id: uuid.UUID | None = None,
    readings: int = 1,
) -> dict[str, Rows]:
    """``ctem_case_versions._read_asset_rows`` of each of *labels*, one statement for all of them.

    *labels* share *family*. ``{}`` when the read reached its cap. Raises when the inventory cannot be read.
    """
    from app.services import ctem_case_versions as versions

    covered, stored = await _covered(db, organization_id, labels)
    found = await versions._read_asset_rows(
        db, organization_id, (), names, family, case_id, readings=readings, stored=stored
    )
    if names is None and len(found) >= versions.MAX_INVENTORY_JOIN_ROWS:
        return {}
    return {label: [dict(row) for row in found if row["product_key"] in keys] for label, keys in covered.items()}


async def _systems(
    db: AsyncSession, organization_id: uuid.UUID, family: str, labels: list[str], case_id: uuid.UUID | None
) -> dict[str, OsRead]:
    from app.services import ctem_case_versions as versions

    covered, stored = await _covered(db, organization_id, labels)
    counted, sources, manifests = await versions._read_rows(db, organization_id, (), family, case_id, stored=stored)
    assets = await versions._read_os_assets(db, organization_id, family)
    platforms = await versions._read_platforms(db, organization_id, (), stored=stored) if counted else {}
    return {
        label: OsRead(([row for row in counted if row[1] in keys], sources, manifests), assets, platforms)
        for label, keys in covered.items()
    }


async def running(
    db: AsyncSession, organization_id: uuid.UUID, labels: Iterable[str], *, case_id: uuid.UUID | None
) -> PlanReads:
    """The rows ``ctem_case_versions.read_running_versions`` compares for each of *labels*, per family group.

    Never raises: a label whose group could not be read is left out.
    """
    out = PlanReads()
    for family, group in by_family(labels).items():
        try:
            async with db.begin_nested():
                if family is None:
                    out.newest.update(await asset_rows(db, organization_id, group, case_id=case_id))
                else:
                    out.systems.update(await _systems(db, organization_id, family, group, case_id))
        except Exception:  # each label then reads its own rows
            logger.info("CTEM patch case products not read together", exc_info=True)
    return out
