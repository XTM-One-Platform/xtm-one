# SPDX-License-Identifier: Apache-2.0

"""Matching a product to the software of the organization."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_availability import recover_failed_read
from app.core.utils import format_exception_message
from app.services.ctem.assets import product_identity

logger = logging.getLogger(__name__)


# Validation donuts mirror the OpenAEV home dashboard, which aggregates
# expectation results over a selectable time window. Default to ~3 months so the
# Prevention / Detection / Vulnerability / Human-response success rates and
# donuts line up with what the home shows for its default range.
AEV_VALIDATION_WINDOW_DAYS = 90


class StackMatcher:
    """:func:`_stack_matches` over one stack, indexed once (#4152).

    The stack is folded by CPE and by product name a single time, so a match reads the few
    entries sharing the node's CPE or name instead of scanning every entry: a view build of an
    organization with 8,000 software matched 3,000 remediating Software and spent 6-23 s in
    that scan. The answer is the one :func:`_stack_matches` gives, first entry in stack order.
    """

    def __init__(self, stack: list[dict[str, Any]]) -> None:
        self._stack = stack
        self._by_cpe: dict[str, list[int]] = {}
        self._by_name: dict[str, list[int]] = {}
        for i, entry in enumerate(stack):
            cpe = (entry.get("cpe") or "").lower()
            if cpe:
                self._by_cpe.setdefault(cpe, []).append(i)
            self._by_name.setdefault((entry.get("product") or "").lower(), []).append(i)

    def __call__(self, node: dict[str, Any]) -> str | None:
        """The stack product *node* stands for, or ``None`` (:func:`_stack_matches`)."""
        cpe = (node.get("cpe") or "").strip().lower()
        name = (node.get("name") or "").strip().lower()
        by_cpe = set(self._by_cpe.get(cpe, ())) if cpe else set()
        for i in sorted(by_cpe | set(self._by_name.get(name, ()))):
            entry = self._stack[i]
            if i in by_cpe or product_identity.conflict(entry, node) is None:
                return str(entry["label"])
        return None


async def organization_software(db: AsyncSession | None) -> list[dict[str, Any]]:
    """What the primary organization runs, as the CVE matcher reads it (#1495), ``[]`` when nothing.

    The Software entities of the asset store (synced and hand-typed, the one
    store since #5261), with the installed version when only one known version
    runs (``organization_software_store.matcher_entries``).
    """
    if db is None:
        return []
    from app.services.inventory import software_store
    from app.services.organizations import primary_organization_id

    try:
        # The organization id alone (#6276): the whole profile row with its settings was read here.
        organization_id = await primary_organization_id(db)
        if organization_id is None:
            return []
        software = await software_store.matcher_software(db, organization_id)
    except Exception as exc:  # a bad stored profile or store never breaks the posture
        logger.warning("CTEM organization software unreadable: %s", format_exception_message(exc))
        await recover_failed_read(db, exc)
        return []
    return software_store.matcher_entries(software)
