# SPDX-License-Identifier: Apache-2.0

"""How old the version read below the fix is on a device of a patch case, and whether it still holds the close (#6723).

A device whose last reading runs the case product below the fix is ``exposed`` while that reading is current. It
is an *old reading* once either is true:

- the inventory's record that gave the reading is marked as no longer returned by its source
  (``OrganizationAssetRecord.missing_since``, written by the sync that owns the record);
- the reading is older than the organization's ``attack_surface.stale_after_days``.

An old reading is no proof of a fix: it stays listed, counted apart, and it holds the close. It lets go of it in one
case only, every condition read here: no issue or signal of the case names the device and no validation ran on it (the
inventory alone added it), its record is marked, no source saw the device on a later day than the reading, none saw
it within the staleness threshold, and no other record of the same device is live.

:func:`judge` is the rule (pure). :func:`mark` puts its answer on the rows, for the case's table
(``ctem_case_asset_table``) and for the close pass (``ctem_case_unaffected_close``), so both judge a device alike.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Contact:
    """One source record of a device: when its source last saw the device, and since when it is not returned."""

    source: str
    seen_at: datetime | None = None
    missing_since: datetime | None = None


def _aware(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def judge(
    reading: Mapping[str, Any] | None,
    contacts: Iterable[Contact],
    *,
    now: datetime,
    stale_days: int,
    named: bool = True,
    live: bool = False,
) -> dict[str, Any] | None:
    """What an old *reading* below the fix says, ``None`` while it is current or has no date (pure).

    *reading* is the row's ``version_reading`` (``{sources, synced_at}``), *contacts* every source record of the
    device. *named*: an issue or a signal of the case names it, or a validation ran on it. *live*: another record of the
    same device was seen within the threshold. The answer is ``{at, sources, missing_since, seen_since,
    holds_close, stale_after_days}``; ``seen_since`` is ``{source, at}`` of the newest contact on a later day than the
    reading, the day being what the row shows.
    """
    at = _aware((reading or {}).get("synced_at"))
    if reading is None or at is None:
        return None
    contacts = list(contacts)
    sources = [str(s) for s in reading.get("sources") or () if s]
    given = [c for c in contacts if c.source in sources]
    # The record that gave the reading: two records of one source on one asset are told apart by their date.
    given = [c for c in given if _aware(c.seen_at) == at] or given
    marks = [_aware(c.missing_since) for c in given]
    missing = max((m for m in marks if m is not None), default=None) if marks and all(marks) else None
    limit = now - timedelta(days=stale_days)
    if missing is None and at >= limit:
        return None
    seen = [(s, c.source) for c in contacts if (s := _aware(c.seen_at)) is not None]
    later = max(((s, source) for s, source in seen if s.date() > at.date()), default=None)
    silent = max([at, *(s for s, _source in seen)]) < limit
    return {
        "at": at.isoformat(),
        "sources": sources,
        "missing_since": missing.isoformat() if missing else None,
        "seen_since": {"source": later[1], "at": later[0].isoformat()} if later else None,
        "holds_close": named or live or missing is None or later is not None or not silent,
        "stale_after_days": stale_days,
    }


def reason(old: Mapping[str, Any]) -> str:
    """The sentence of an old reading, as the agents read it: its dates, and whether the case waits for it (pure)."""
    by = f" by {', '.join(old['sources'])}" if old.get("sources") else ""
    text = f"last read below the fix on {str(old['at'])[:10]}{by}"
    if old.get("missing_since"):
        text += f", which no longer returns this device since {str(old['missing_since'])[:10]}"
    if later := old.get("seen_since"):
        return f"{text}; seen by {later['source']} on {str(later['at'])[:10]}, needs a new reading"
    if old["holds_close"]:
        return f"{text}; needs a new reading"
    return f"{text}; {left_aside(old['stale_after_days'])}, the case does not wait for it"


def left_aside(stale_days: int, *, one: bool = True) -> str:
    """Why an old reading does not hold the close, beside its source's silence: true of no reading that holds it (pure)."""
    it = "it" if one else "them"
    return (
        f"only the inventory names {it} and no source has seen {it} for over {stale_days} day{'s' * (stale_days != 1)}"
    )


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


async def _contacts(
    db: AsyncSession, organization_id: uuid.UUID, ids: Iterable[uuid.UUID], *, since: datetime
) -> tuple[dict[str, list[Contact]], set[str]]:
    """The source records of each asset of *ids*, and the assets another live record of the same device keeps (#5625)."""
    from app.models.organization_asset import OrganizationAssetSource as Src
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.ctem.assets import live_devices

    found = await db.execute(
        select(Src, Rec.missing_since)
        .outerjoin(
            Rec,
            and_(
                Rec.organization_id == Src.organization_id,
                Rec.source == Src.source,
                Rec.external_id == Src.external_id,
            ),
        )
        .where(Src.organization_id == organization_id, Src.asset_id.in_(sorted(set(ids))))
    )
    out: dict[str, list[Contact]] = {}
    records: list[Any] = []
    for record, missing in found.all():
        out.setdefault(str(record.asset_id), []).append(Contact(str(record.source), record.last_seen_at, missing))
        records.append(record)
    twins = await live_devices.live_devices(db, organization_id, records, since=since)
    return out, {str(r.asset_id) for r in records if live_devices.live_twin(r, twins, since) is not None}


async def mark(
    db: AsyncSession,
    case: Any,
    rows: Iterable[dict[str, Any]],
    *,
    now: datetime | None = None,
    stale_days: int | None = None,
) -> None:
    """Set ``old_reading`` (:func:`judge`) on the *rows* of a patch *case* read below the fix on an old reading.

    Nothing is read when no row is below the fix. What cannot be read leaves the rows as they are: exposed.
    """
    from app.services.ctem.assets.asset_keys import asset_key
    from app.services.ctem.assets.case_assets import attached_assets
    from app.services.ctem.assets.case_versions import JOINED_FROM_INVENTORY, patch_case_members
    from app.services.ctem.assets.live_devices import stale_after_days

    rows = list(rows)
    organization_id = getattr(case, "organization_id", None)
    targets = [
        (row, asset_id)
        for row in rows
        if row.get("status") == "below_fixed"
        and (row.get("version_reading") or {}).get("synced_at")
        and (asset_id := _uuid(row.get("asset_id"))) is not None
    ]
    if not targets or organization_id is None:
        return
    now = now or datetime.now(UTC)
    # A device an issue names under another name than the inventory's has a row of its own on the same asset.
    named = {str(r["asset_id"]) for r in rows if r.get("asset_id") and r.get("joined_from") != JOINED_FROM_INVENTORY}
    if any(str(asset_id) not in named for _row, asset_id in targets):
        # The page reads the issues live, and a source that forgot the device no longer lists it there: the signals of
        # the case still name it, and the close pass reads those.
        _names, _products, members = await patch_case_members(db, case)
        named.update(members or ())
    tested = {asset_key(a.get("name")) for a in attached_assets(getattr(case, "validations", None))}
    try:
        async with db.begin_nested():
            days = stale_days if stale_days is not None else await stale_after_days(db, organization_id)
            contacts, live = await _contacts(
                db, organization_id, [asset_id for _row, asset_id in targets], since=now - timedelta(days=days)
            )
    except Exception:  # the age of a reading never breaks a case read: the row keeps its state
        logger.warning("CTEM case %s: the age of its readings is unread", getattr(case, "id", None), exc_info=True)
        return
    for row, asset_id in targets:
        key = str(asset_id)
        old = judge(
            row["version_reading"],
            contacts.get(key, ()),
            now=now,
            stale_days=days,
            named=key in named or asset_key(row.get("name")) in tested,
            live=key in live,
        )
        if old:
            row["old_reading"] = old
