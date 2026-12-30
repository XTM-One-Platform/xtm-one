# SPDX-License-Identifier: Apache-2.0

"""What the activity of an endpoint sensor is, for every reader (#7319).

An EDR's ``last_seen`` is a check-in, and so is a status saying the sensor is active: a device whose sensor sends
nothing can still be called active. For a source that can prove activity (its provider declares a ``sensor_activity``
module), the one rule is:

- a record known silent stays silent whatever status follows (:func:`kept_silence`), however many syncs, and
  ``sensor_returned_at`` keeps the date of its first active reading since;
- only data the sensor sent ends the silence (:func:`settled`), read from the source by the daily inventory
  evaluation (``ctem/cases/sensor_refresh``);
- when the source refuses that read, a device leaves its silence once it was reported active for the whole
  staleness threshold with no silent reading in between. A read that failed for another reason changes nothing.

A source that gives no such proof is read as before: its check-in is its activity.
"""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

SILENT = "silent"
ACTIVE = "active"


@dataclass(frozen=True)
class ActivityRead:
    """What a source answered on the last activity of some of its devices."""

    #: Device id (lower case) to its last activity; a device absent sent none in :attr:`lookback_days`.
    events: dict[str, datetime] = field(default_factory=dict)
    lookback_days: int = 0
    #: Why it was not read, in plain words; ``""`` when read.
    error: str = ""
    #: The source refused the read (a permission is missing), so trying again changes nothing.
    refused: bool = False


@dataclass(frozen=True)
class ActivityReading:
    """How a source proves the activity of its devices: the ``ACTIVITY`` of the module its provider declares."""

    #: ``(bearer, device ids)`` to what the source answers. Never raises.
    read: Callable[[str, list[str]], Awaitable[ActivityRead]]
    #: The exchange of the stored credential for the bearer it reads with: ``(bearer, reason)``.
    exchange: Callable[[str, str], Awaitable[tuple[str | None, str]]]
    #: Devices one read asks for at most.
    batch: int = 200


def reading_of(source: str) -> ActivityReading | None:
    """How *source* proves activity, ``None`` when it does not."""
    from app.services.ctem.signals.signal_sources import ACTIVITY_READERS

    module = ACTIVITY_READERS.get(str(source or "").lower())
    if not module:
        return None
    reading = importlib.import_module(module).ACTIVITY
    if not isinstance(reading, ActivityReading):
        raise TypeError(f"{source}: ACTIVITY is no ActivityReading")
    return reading


def provable_sources() -> tuple[str, ...]:
    """The sources that can prove the activity of a sensor."""
    from app.services.ctem.signals.signal_sources import ACTIVITY_READERS

    return tuple(sorted(ACTIVITY_READERS))


def stamp(value: Any) -> datetime | None:
    """*value* as an aware time, ``None`` when it is not one (pure)."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def activity(fields: Any, check_in: datetime | None) -> tuple[datetime | None, bool]:
    """``(last activity, silent)`` of an EDR record (pure): never the check-in of a silent sensor (#5617)."""
    data = fields if isinstance(fields, dict) else {}
    if str(data.get("sensor_status") or "").lower() != SILENT:
        return stamp(check_in), False
    return stamp(data.get("sensor_active_at")), True


def kept_silence(source: str, before: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, str]:
    """The sensor fields a sync's row *value* takes from its stored row *before* (pure).

    Empty unless the stored sensor is silent, the source can prove activity and the row does not say silent again.
    """
    if before.get("sensor_status") != SILENT or source not in provable_sources():
        return {}
    if value.get("sensor_status") == SILENT:
        return {"sensor_active_at": str(before.get("sensor_active_at") or ""), "sensor_returned_at": ""}
    returned = ""
    if value.get("sensor_status") == ACTIVE:
        returned = str(before.get("sensor_returned_at") or value.get("last_seen") or "")
    return {
        "sensor_status": SILENT,
        "sensor_active_at": str(before.get("sensor_active_at") or ""),
        "sensor_returned_at": returned,
    }


@dataclass(frozen=True)
class Finding:
    """The silent-sensor findings of one device: whether one is open, and when the latest was first seen."""

    open: bool = False
    sighting: datetime | None = None

    def with_(self, other: Finding | None) -> Finding:
        """Both findings of one device as one: an open one wins, then the latest sighting."""
        if other is None or (self.open and not other.open):
            return self
        if other.open and not self.open:
            return other
        dates = [d for d in (self.sighting, other.sighting) if d is not None]
        return Finding(self.open, max(dates) if dates else None)


def settled(
    fields: Mapping[str, Any],
    check_in: datetime | None,
    device: str,
    read: ActivityRead,
    finding: Finding | None,
    *,
    stale_days: int,
    now: datetime,
) -> dict[str, str]:
    """The sensor fields of a record once its source was asked for its activity (pure); empty when nothing changes.

    A record stored active is only judged through its *finding*: activity after that finding was first seen proves
    its return, none makes it silent again. An unread activity makes it silent only while the finding is open.
    """
    status = str(fields.get("sensor_status") or "")
    if status not in (SILENT, ACTIVE) or (status == ACTIVE and finding is None):
        return {}
    claimed = status == ACTIVE
    active_at = None if claimed else stamp(fields.get("sensor_active_at"))
    returned = stamp(check_in) if claimed else stamp(fields.get("sensor_returned_at"))
    sighting = finding.sighting if finding else None
    event = read.events.get(device.lower())
    if event is not None:
        if claimed and sighting is not None and event > sighting:
            return {}
        if not claimed and returned is not None and event >= returned and (sighting is None or event > sighting):
            status, returned = ACTIVE, None
        else:
            status = SILENT
        active_at = event
    elif not read.error:
        status = SILENT
        if active_at is not None and active_at >= now - timedelta(days=read.lookback_days):
            active_at = None  # the source holds no data that recent: the stored date was a check-in
    else:
        is_open = finding is not None and finding.open
        if claimed and not is_open:
            return {}
        status = SILENT
        if is_open and active_at is not None and sighting is not None and active_at > sighting:
            active_at = None  # not proven, and it would end the finding
        seen = stamp(check_in)
        if read.refused and returned and seen and seen - returned >= timedelta(days=stale_days):
            status, active_at, returned = ACTIVE, seen, None
    after = {
        "sensor_status": status,
        "sensor_active_at": active_at.isoformat() if active_at else "",
        "sensor_returned_at": returned.isoformat() if returned else "",
    }
    was = {
        "sensor_status": str(fields.get("sensor_status") or ""),
        "sensor_active_at": _iso(fields.get("sensor_active_at")),
        "sensor_returned_at": _iso(fields.get("sensor_returned_at")),
    }
    return {} if after == was else after


def _iso(value: Any) -> str:
    at = stamp(value)
    return at.isoformat() if at else ""


#: The evidence of a control member: its last activity, and the check-in that let it leave when activity is refused.
LAST_EVENT = "sensor_last_event"
LASTING_ACTIVE = "sensor_lasting_active_at"


def member_activity(evidence: Any) -> datetime | None:
    """The activity the evidence of a silent-sensor control member proves (pure)."""
    data = evidence if isinstance(evidence, dict) else {}
    return stamp(data.get(LAST_EVENT)) or stamp(data.get(LASTING_ACTIVE))


def ends_silence(at: datetime | None, sighting: datetime | None, limit: datetime) -> bool:
    """Whether activity *at* ends a silent-sensor finding (pure): within the threshold, and after its first sighting."""
    return at is not None and at >= limit and (sighting is None or at > sighting)


async def ask(reading: ActivityReading, bearers: list[str], ids: list[str]) -> ActivityRead:
    """The last activity of *ids* over every connected integration (each may hold some of the devices).

    A device no integration dates is known to be silent only when all of them answered. Never raises.
    """
    if not bearers:
        return ActivityRead(error="no connected integration of the source could be read")
    events: dict[str, datetime] = {}
    failed: list[ActivityRead] = []
    lookback = 0
    for bearer in bearers:
        answer = await reading.read(bearer, ids)
        if answer.error:
            failed.append(answer)
            continue
        lookback = answer.lookback_days if not lookback else min(lookback, answer.lookback_days)
        for device, at in answer.events.items():
            if device not in events or at > events[device]:
                events[device] = at
    if not failed:
        return ActivityRead(events=events, lookback_days=lookback)
    return ActivityRead(
        events=events, lookback_days=lookback, error=failed[0].error, refused=all(f.refused for f in failed)
    )
