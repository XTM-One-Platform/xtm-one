# SPDX-License-Identifier: Apache-2.0

"""A silent-sensor signal whose device sent data again before any case took it (#7436).

The scope gate may hold such a signal for days, then confirm it on its scope alone. What ends a silent sensor in a case
(``case_rescope.decide_member``) is asked again before the signal opens or joins one, with one difference: only
activity after its latest sighting counts. Older activity says nothing, since the source called the device silent after
it, and any other reason a member leaves a case for is left to the daily evaluation.

An ended signal is discarded and its key freed, so the device going silent again records a new signal. A signal a
person put in a case is never refused, and an inventory that cannot be read refuses nothing.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal
from app.services import sensor_activity
from app.services.ctem.assets import live_devices
from app.services.ctem.cases import case_rescope as rules
from app.services.ctem.cases import member_ends
from app.services.ctem.scoping import coverage_causes, person_choice

logger = logging.getLogger(__name__)

#: The verdicts given on the activity of the sensor itself.
_BY_ACTIVITY: frozenset[str] = frozenset({rules.SEEN_AGAIN, rules.UNDER_THRESHOLD})

#: The ended signals of a pass, by id.
Ended = Mapping[uuid.UUID, rules.Verdict]


def _asked(signal: Any) -> bool:
    """Whether *signal* reports a silent sensor, and no person chose its case (pure)."""
    if signal.trigger_path == "control_decay":
        silent = coverage_causes.is_silent_sensor(signal)
    else:
        silent = (
            signal.trigger_path == "blind_spot"
            and member_ends.sensor_device(str(signal.dedupe_key or ""))[0] == "sensor_silent"
        )
    return silent and not person_choice.opened_by_person(signal)


async def ended(
    db: AsyncSession, signals: Iterable[CtemSignal], *, now: datetime | None = None
) -> dict[uuid.UUID, rules.Verdict]:
    """The verdict of each of *signals* whose silence ended since it was last seen; the inventory is read once for all.

    No read when none of them reports a silent sensor.
    """
    by_org: dict[uuid.UUID, list[CtemSignal]] = defaultdict(list)
    for signal in signals:
        if _asked(signal):
            by_org[signal.organization_id].append(signal)
    out: dict[uuid.UUID, rules.Verdict] = {}
    for organization_id, asked in by_org.items():
        try:
            # A savepoint: a failed read never aborts the transaction that goes on to open the cases.
            async with db.begin_nested():
                out.update(await _ended_of(db, organization_id, asked, now or datetime.now(UTC)))
        except Exception:
            logger.warning(
                "CTEM silent sensors of %s: the inventory is unreadable, their signals open as decided",
                organization_id,
                exc_info=True,
            )
    return out


async def _ended_of(
    db: AsyncSession, organization_id: uuid.UUID, signals: list[CtemSignal], now: datetime
) -> dict[uuid.UUID, rules.Verdict]:
    from app.services.organization import profile as org_context

    _version, profile = await org_context.current_profile(db, organization_id)
    surface = getattr(profile, "attack_surface", None)
    stale_days = int(getattr(surface, "stale_after_days", 0) or live_devices.DEFAULT_STALE_DAYS)
    coverage = await rules._coverage_context(db, organization_id, signals)
    out: dict[uuid.UUID, rules.Verdict] = {}
    for signal in signals:
        verdict = rules.decide_member(
            signal,
            records={},
            sync_ids=set(),
            hosts={},
            now=now,
            stale_days=stale_days,
            coverage=coverage,
            since=sensor_activity.stamp(signal.last_seen_at),
        )
        if not verdict.holds and verdict.reason in _BY_ACTIVITY:
            out[signal.id] = verdict
    return out


async def opens_nothing(db: AsyncSession, signal: CtemSignal, *, now: datetime, known: Ended | None = None) -> bool:
    """Discard *signal* when its silence ended; whether it opens and joins nothing. The caller commits.

    *known*: what :func:`ended` answered for the pass, so the inventory is not read again for each signal.
    """
    if not _asked(signal):
        return False
    verdict = (await ended(db, [signal], now=now) if known is None else known).get(signal.id)
    if verdict is None:
        return False
    seen = signal.last_seen_at
    # Another transaction may have recorded a new sighting, or decided the signal, since it was read.
    await db.flush()
    await db.refresh(signal, with_for_update=True)
    if signal.state != "confirmed":
        return True
    if signal.last_seen_at != seen:
        return False
    rules.withdraw(
        signal,
        reason=f"the sensor sent data again after the finding ({verdict.reason}): {verdict.evidence}",
        code=rules.REASON_CODE,
        params={"why": verdict.reason, "last_seen_at": seen.isoformat()},
        at=now,
    )
    logger.info("CTEM signal %s opens no case: %s", signal.id, verdict.evidence)
    return True
