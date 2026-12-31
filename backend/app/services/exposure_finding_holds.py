# SPDX-License-Identifier: Apache-2.0

"""When a finding its source stopped listing is proven gone, and when it is held (#6632).

Some sources drop the findings of a device that went silent: Defender Vulnerability Management shows them for up to
30 days, then no longer, while the device itself stays listed. A finding missing from such a read is not a fix.

The one rule (:func:`settle`, pure): a finding its source no longer lists is proven gone only when the device sent
sensor data after the finding was last listed. No newer data, or no date at all, holds it:

- a held finding keeps the state ``open``, so it stays counted as exposed and pushed as such; ``held_at`` says the
  source no longer lists it, ``silent_since`` the device's last contact when it is known;
- when a device that had held findings sends data again but its whole list is empty, the source may not have assessed
  it yet: the first such read is noted (``returned_at``) and a later one with newer data settles it;
- a device called active whose source refuses to give its sensor data (#7319) settles its held findings only once it
  was called so for the whole staleness threshold (``claimed_at``), from the first such read (``returned_at``);
- a finding already marked fixed whose device was not in contact since it was last listed is held again: that is how
  the rows an older build closed on silence are repaired, at the next read of their source. So is one of a device the
  source proves sent no data since (#7319), marked fixed on a status alone. One whose device spoke after it was last
  listed stays fixed, however long the device is silent later (:func:`silent_since_listed`).

A source whose read gives no device dates (``activity`` not given to ``exposure_findings.record``) keeps the plain
rule: no longer listed by a whole read is fixed. ``record`` applies this rule and stores its answer on the finding;
``code_findings.record_findings`` closes no case member of a finding :func:`held_ids` names, so the finding and
its case never disagree.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.sensor_activity import stamp

#: Finding keys one statement of :func:`held_ids` binds at most.
KEYS_PER_STATEMENT = 1000


@dataclass(frozen=True)
class DeviceActivity:
    """What a read says of one device's life, apart from its findings."""

    #: The last sensor data proven sent; ``None`` when the source does not prove any.
    active_at: datetime | None = None
    #: The last contact of any kind (a check-in): the device sent nothing after it.
    contact_at: datetime | None = None
    #: The device checks in but its sensor sends no data: its last contact is not the start of its silence.
    sensor_silent: bool = False
    #: #7319: the source holds no sensor data of the device after this time, when it was asked.
    quiet_since: datetime | None = None
    #: #7319: the check-in of a device called active whose sensor data the source refuses to give, and how long it must
    #: be called so before its findings settle.
    claimed_at: datetime | None = None
    claim_lasts: timedelta = timedelta(0)


@dataclass(frozen=True)
class Hold:
    """Why a finding is held: the device's silence (since when, if known), or its return, not assessed yet."""

    silent_since: datetime | None = None
    returned_at: datetime | None = None


@dataclass(frozen=True)
class Unlisted:
    """A stored finding of a device read whole that the read does not list."""

    id: uuid.UUID
    state: str
    last_seen_at: datetime
    hold: Hold | None = None


@dataclass
class Settled:
    fixed: list[uuid.UUID] = field(default_factory=list)
    held: dict[Hold, list[uuid.UUID]] = field(default_factory=dict)


def activity_of(row: Mapping[str, Any]) -> DeviceActivity:
    """The activity an inventory row states (``last_seen``, ``sensor_status``, ``sensor_active_at``) (pure)."""
    return DeviceActivity(
        active_at=stamp(row.get("sensor_active_at")),
        contact_at=stamp(row.get("last_seen")),
        sensor_silent=row.get("sensor_status") == "silent",
    )


def proven_gone(last_listed: datetime | None, activity: DeviceActivity | None) -> bool:
    """Whether the device sent data after the finding was last listed (pure); an unknown date proves nothing."""
    active_at = activity.active_at if activity else None
    return last_listed is not None and active_at is not None and active_at > last_listed


def silent_since_listed(last_listed: datetime | None, activity: DeviceActivity | None) -> bool:
    """Whether the device sent nothing after the finding was last listed (pure): what undoes a fix said before.

    A later silence proves nothing against a fix proven while the device still spoke; an unknown date undoes nothing.
    """
    ends = (activity.contact_at, activity.quiet_since) if activity else ()
    return last_listed is not None and any(at is not None and at <= last_listed for at in ends)


def settle(rows: Iterable[Unlisted], activity: DeviceActivity | None, *, list_empty: bool) -> Settled:
    """What the findings of one device its source no longer lists become (pure): THE one rule, see the module.

    Only what changes is answered: a finding already held for the same reason, and a fixed one with nothing
    against it, are left out.
    """
    rows = list(rows)
    out = Settled()
    active_at = activity.active_at if activity else None
    contact_at = activity.contact_at if activity else None
    silence = Hold(silent_since=None if activity is None or activity.sensor_silent else contact_at)
    holds = [r.hold for r in rows if r.state == "open" and r.hold is not None]
    back = max((h.returned_at for h in holds if h.returned_at), default=None)
    # The first read of a returned device, or the same data read again.
    unassessed = list_empty and bool(holds) and (back is None or active_at is None or active_at <= back)
    claimed_at = activity.claimed_at if activity else None
    lasts = activity.claim_lasts if activity else timedelta(0)
    lasted = claimed_at is not None and back is not None and claimed_at - back >= lasts
    for row in rows:
        if row.state != "open":
            if silent_since_listed(row.last_seen_at, activity):
                out.held.setdefault(silence, []).append(row.id)
            continue
        if claimed_at is not None:
            if lasted and claimed_at > row.last_seen_at:
                out.fixed.append(row.id)
                continue
            hold = Hold(returned_at=back or claimed_at)
        elif not proven_gone(row.last_seen_at, activity):
            hold = silence
        elif unassessed:
            hold = Hold(returned_at=back or active_at)
        else:
            out.fixed.append(row.id)
            continue
        if row.hold != hold:
            out.held.setdefault(hold, []).append(row.id)
    return out


async def settle_device(
    db: AsyncSession,
    unlisted: Iterable[Any],
    activity: DeviceActivity | None,
    *,
    list_empty: bool,
    now: datetime,
) -> tuple[int, int]:
    """Apply :func:`settle` to the findings of one device the *unlisted* clauses match; ``(fixed, newly held)``.

    One read, then one statement per outcome, whatever the number of findings. The caller commits.
    """
    from app.models.exposure_finding import ExposureFinding as F

    ends = (activity.contact_at, activity.quiet_since) if activity else ()
    wanted = F.state == "open"
    if since := [at for at in ends if at is not None]:
        wanted = or_(wanted, and_(F.state == "fixed", F.last_seen_at >= min(since)))
    found = await db.execute(
        select(F.id, F.state, F.last_seen_at, F.held_at, F.silent_since, F.returned_at).where(*unlisted, wanted)
    )
    rows = [
        Unlisted(i, state, seen, Hold(silent, returned) if held is not None else None)
        for i, state, seen, held, silent, returned in found.all()
    ]
    settled = settle(rows, activity, list_empty=list_empty)
    if settled.fixed:
        await db.execute(
            update(F)
            .where(F.id.in_(settled.fixed))
            .values(state="fixed", fixed_at=now, held_at=None, silent_since=None, returned_at=None, updated_at=now)
            .execution_options(synchronize_session=False)
        )
    for hold, ids in settled.held.items():
        await db.execute(
            update(F)
            .where(F.id.in_(ids))
            .values(
                state="open",
                fixed_at=None,
                held_at=func.coalesce(F.held_at, now),
                silent_since=hold.silent_since,
                returned_at=hold.returned_at,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
    return len(settled.fixed), sum(len(ids) for ids in settled.held.values())


async def held_ids(
    db: AsyncSession,
    gone: Iterable[str],
    *,
    organization_id: uuid.UUID,
    provider: str,
    integration_id: str | None,
    activity: Mapping[str, DeviceActivity],
) -> set[str]:
    """Which of the *gone* signal keys (``<device>:...``) of one read are not proven gone, so close nothing.

    The findings layer already holds the answer (:func:`settle_device`): a key whose finding is still open there is
    held, whether by the rule or because its device could not be written. A key with no finding of its own (one row
    stands for a CVE two products of a device share, or the row expired) is judged on the date its signal was last
    seen: closed at source on every case (``source_closed.closed_keys``, #7453), as a finding marked fixed; still open
    on one, it follows its device's held findings, else the rule of an open finding.
    """
    from app.models.ctem_signal import CtemSignal as S
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.ctem.cases import source_closed
    from app.services.exposure_finding_issues import names_issue
    from app.services.exposure_findings import provider_keys

    keys = sorted(set(gone))
    layer = (
        F.organization_id == organization_id,
        F.source_provider.in_(provider_keys([provider])),
        F.integration_id == str(integration_id or "").lower()[:64],
    )
    held: set[str] = set()
    for start in range(0, len(keys), KEYS_PER_STATEMENT):
        batch = keys[start : start + KEYS_PER_STATEMENT]
        found = await db.execute(select(F.external_id, F.state, F.other_issues).where(*layer, names_issue(batch)))
        asked = set(batch)
        states = {str(k): state for lead, state, others in found.all() for k in (lead, *(others or ())) if k in asked}
        held |= {key for key, state in states.items() if state == "open"}
        alone = {key: key.split(":", 1)[0] for key in batch if key not in states}
        if not alone:
            continue
        devices = (
            await db.execute(
                select(F.asset_key)
                .where(*layer, F.asset_key.in_(sorted(set(alone.values()))), F.held_at.is_not(None))
                .distinct()
            )
        ).scalars()
        waiting = set(devices.all())
        seen = await db.execute(
            select(S.source_external_id, func.max(S.last_seen_at))
            .where(
                S.organization_id == organization_id,
                S.source_provider == provider,
                S.source_external_id.in_(sorted(alone)),
            )
            .group_by(S.source_external_id)
        )
        last = {str(key): at for key, at in seen.all()}
        closed = await source_closed.closed_keys(
            db, organization_id=organization_id, provider=provider, keys=sorted(alone)
        )
        held |= {
            key
            for key, device in alone.items()
            if (
                silent_since_listed(last.get(key), activity.get(device))
                if key in closed
                else device in waiting or not proven_gone(last.get(key), activity.get(device))
            )
        }
    return held
