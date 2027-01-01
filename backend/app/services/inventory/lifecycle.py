# SPDX-License-Identifier: Apache-2.0

"""The inventory tags that say an asset's life ended, and a marked machine its sources saw again (#7561)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: The inventory tags that state a lifecycle end (``AssetEntry.tags``): the only proof of an archive.
LIFECYCLE_TAGS: frozenset[str] = frozenset({"archived", "decommissioned", "retired"})


def marks(tags: Any) -> list[str]:
    """The lifecycle tags among *tags*, sorted (anything but a list holds none)."""
    if not isinstance(tags, (list, tuple)):
        return []
    return sorted({str(t).strip().lower() for t in tags} & LIFECYCLE_TAGS)


async def seen_after_mark(
    db: AsyncSession, organization_id: uuid.UUID, records: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """When a source saw an asset after a person or an agent marked it ended, else ``None`` (#7561).

    *records* are the asset's source records as ``asset_store.get_asset`` answers them. Nothing lifts the mark: the
    answer says it is in doubt. A source that sends the tag itself states the end of an asset it still lists, which
    is no contradiction, so its marks are left out.
    """
    from app.models.organization_asset_record import OrganizationAssetChange as Change
    from app.services.inventory.asset_records import written_by_source

    held = {uuid.UUID(str(r["id"])): marks((r.get("fields") or {}).get("tags")) for r in records if r.get("id")}
    marked = [record_id for record_id, tags in held.items() if tags]
    if not marked:
        return None
    found = await db.execute(
        select(Change.entity_id, Change.at, Change.origin, Change.before["tags"], Change.after["tags"])
        .where(
            Change.organization_id == organization_id,
            Change.entity == "record",
            Change.entity_id.in_(marked),
            Change.op.in_(("create", "update")),
            Change.after.has_key("tags"),
        )
        .order_by(Change.id.desc())
    )
    # Each tag still held has its own newest addition: a tag a source sends later hides no mark made by hand.
    newest: dict[tuple[uuid.UUID, str], tuple[datetime, str]] = {}
    for record_id, at, origin, before, after in found.all():
        for tag in set(marks(after)) - set(marks(before)):
            if tag in held[record_id]:
                newest.setdefault((record_id, tag), (at, str(origin)))
    by_hand = {key: at for key, (at, origin) in newest.items() if not written_by_source(origin)}
    if not by_hand:
        return None
    marked_at = max(by_hand.values())
    tags = sorted({tag for _record_id, tag in by_hand})
    seen = [(_when(r["last_seen"]), str(r.get("source") or "")) for r in records if r.get("last_seen")]
    last = max(seen, default=None)
    if last is None or last[0] <= marked_at:
        return None
    return {
        "tags": tags,
        "marked_at": marked_at.isoformat(),
        "seen_at": last[0].isoformat(),
        "source": last[1],
        "note": "a source saw this asset after it was marked; the mark stays until a person removes it",
    }


def _when(value: Any) -> datetime:
    at = datetime.fromisoformat(str(value))
    return at if at.tzinfo else at.replace(tzinfo=UTC)
