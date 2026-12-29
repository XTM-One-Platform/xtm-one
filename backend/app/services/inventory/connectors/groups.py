# SPDX-License-Identifier: Apache-2.0

"""The asset group sources (#1556): one reader each, reached by source key.

Each source answers its groups and, per group, the ``external_id`` of its member assets in the same
source, so the sync binds them to the asset records that source created (whatever source the merged asset
came from first). A group whose member list could not be read whole is answered without members: its
stored memberships are left untouched, never cut to a partial read.

A new source is one reader (``credential`` and ``read_groups``) and its line in :data:`READERS`.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.database import release_db_connection_before_loop
from app.core.failures import failure
from app.core.utils import format_exception_message
from app.services.inventory.connectors import (
    aws,
    azure,
    crowdstrike,
    gcp,
    intune_groups,
    kubernetes,
    prisma,
    qualys,
    rapid7,
    runzero,
    sentinelone,
    servicenow,
    tanium,
    tenable,
    wiz,
)
from app.services.inventory.connectors.source_access import (
    MAX_MEMBERS_PER_GROUP,
    GroupRead,
    GroupReader,
    group_row,
    matches_search,
)

#: The readers of this package build their groups with these.
__all__ = ["LABELS", "MAX_MEMBERS_PER_GROUP", "READERS", "GroupRead", "group_row", "matches_search", "read_groups"]

logger = logging.getLogger(__name__)

READERS: dict[str, GroupReader] = {
    intune_groups.INTUNE: intune_groups,
    tanium.TANIUM: tanium,
    crowdstrike.CROWDSTRIKE: crowdstrike,
    servicenow.SERVICENOW: servicenow,
    wiz.WIZ: wiz,
    aws.AWS: aws,
    azure.AZURE: azure,
    gcp.GCP: gcp,
    tenable.TENABLE: tenable,
    qualys.QUALYS: qualys,
    rapid7.RAPID7: rapid7,
    kubernetes.KUBERNETES: kubernetes,
    sentinelone.SENTINELONE: sentinelone,
    prisma.PRISMA: prisma,
    runzero.RUNZERO: runzero,
}
#: Source -> the product as its messages name it.
LABELS: dict[str, str] = {source: reader.LABEL for source, reader in READERS.items()}


async def read_groups(db: Any, user_id: str, source: str, filters: dict[str, Any], *, limit: int) -> GroupRead:
    """The groups of *source* and their members, with the administrator's integration (a failure is answered)."""
    try:
        reader = READERS[source]
        token, reason = await reader.credential(db, user_id)
        if not token:
            return GroupRead(error=failure(f"{source}: {reason}", reason))
        await release_db_connection_before_loop(db)  # never kept across the source's calls (#7308)
        return await reader.read_groups(token, filters, limit=limit)
    except Exception as exc:  # reported, never guessed
        logger.warning("%s group read failed: %s", source, format_exception_message(exc))
        return GroupRead(error=failure(f"{source}: {type(exc).__name__}", exc))
