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
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

Rows = list[dict[str, Any]]


@dataclass(frozen=True)
class OsRead:
    """What the grouped read of one operating system label answers."""

    #: The answer of ``inventory_rows.read_rows``.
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
    from app.services.ctem.assets.product_keys import os_family_of, product_keys

    out: dict[str | None, list[str]] = {}
    for label in dict.fromkeys(labels):
        if product_keys(label):
            out.setdefault(os_family_of(label), []).append(label)
    return out








