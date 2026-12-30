# SPDX-License-Identifier: Apache-2.0

"""The one case of the devices whose EDR sensor checks in but sends no data (#7319).

A coverage finding and a control reading report that fault apart, each on its own key before this. The case is keyed on
the coverage cause; an existing control case takes that key, or folds with the coverage case. Two other sensor states
(``case_keys.SENSOR_STATE_CONTROLS``) are the same fault only for a device the inventory evaluation follows here: such a
device leaves the case of its state, which folds too once it follows no other device.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import asset_keys, case_devices
from app.services.ctem.cases import case_fold, case_locks, coverage_cases, coverage_titles
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import open_cases

logger = logging.getLogger(__name__)

#: Why a control case folds into the case of the silent sensors: on the merge event, which the History does not print.
MERGE_REASON = "one case for a sensor that sends no data (#7319)"
#: The History note of a case that takes the key of the silent sensors: a person reads it, so no key and no issue number.
ADOPTED_NOTE = "This case now follows the devices whose EDR sensor checks in but sends no data."
#: The ``reason`` lead of a member closed because its device is followed on the case of the silent sensors.
FOLLOWED = "the same silent sensor is followed by"
#: The states a case is in once its repair was approved.
_APPROVED_STATES = ("remediating", "validating")


def survivor_first(cases: list[Any]) -> list[Any]:
    """*cases*, the one that keeps the work first (pure): an approved repair or a ticket, then the oldest."""

    def rank(case: Any) -> tuple[int, datetime, str]:
        worked = int(case.state in _APPROVED_STATES) + int(bool(case.tickets))
        return -worked, clock.as_utc(case.created_at) or datetime.max.replace(tzinfo=UTC), str(case.id)

    return sorted(cases, key=rank)


async def open_devices(db: AsyncSession, case: CtemCase) -> set[str]:
    """The devices the open members of *case* name."""
    devices = await case_devices.case_devices(db, case)
    return {asset_keys.asset_key(name) for name in devices.names(open_only=True)}


async def followed_devices(db: AsyncSession, organization_id: uuid.UUID) -> set[str]:
    """The names (lower case) of the devices with an open member on the open case of the silent sensors."""
    rows = await db.execute(
        select(CtemCase.keys, CtemSignal.subject_ref)
        .join(CtemCaseIssue, CtemCaseIssue.case_id == CtemCase.id)
        .join(CtemSignal, CtemCaseIssue.external_id == cast(CtemSignal.id, String))
        .where(
            CtemCase.organization_id == organization_id,
            CtemCase.state.in_(OPEN_STATES),
            CtemCase.demo.is_(False),
            CtemCase.remediation_kind == "restore_coverage",
            CtemCaseIssue.source == case_devices.SIGNAL_SOURCE,
            CtemCaseIssue.open.is_(True),
        )
    )
    return {
        str(name or "").strip().lower() for keys, name in rows.all() if case_keys.SILENT_SENSOR_KEY in (keys or [])[:1]
    }


async def adopt(db: AsyncSession, case: CtemCase, *, now: datetime) -> bool:
    """Bring *case* to the key, kind and path of the silent sensors, one open member per device; whether it changed.

    Its state, owner, decisions and tickets are left as they are. The caller holds the key's lock and commits.
    """
    old = list(case.keys or [])
    rest = [k for k in old if k != case_keys.SILENT_SENSOR_KEY and k not in case_keys.SENSOR_STATE_CONTROLS]
    keys = [case_keys.SILENT_SENSOR_KEY, *rest]
    changed = (old, case.remediation_kind, case.trigger_path) != (keys, "restore_coverage", "blind_spot")
    if changed:
        rekeyed = old[:1] != keys[:1]
        case.keys, case.remediation_kind, case.trigger_path = keys, "restore_coverage", "blind_spot"
        if rekeyed:
            db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "note", now, to_value=keys[0], reason=ADOPTED_NOTE))
        await coverage_titles.retitle_coverage_cause(db, case, now=now, rolled_up=rekeyed)
    await coverage_cases.settle_coverage_case(db, case, now=now)
    return changed


async def adopt_alone(db: AsyncSession, case: CtemCase, *, now: datetime) -> bool:
    """:func:`adopt` a case no other one folds with, read again under its lock; whether it changed."""
    kept = ((case.keys or [""])[0], case.remediation_kind, case.trigger_path)
    if kept == (case_keys.SILENT_SENSOR_KEY, "restore_coverage", "blind_spot"):
        return False
    await open_cases.hold_key_lock(db, case.organization_id, case.vertical, case_keys.SILENT_SENSOR_KEY)
    return await case_locks.held_for_rekey(db, case) and await adopt(db, case, now=now)


async def fold_sensor_states(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, cases: list[CtemCase], *, now: datetime
) -> list[tuple[CtemCase, list[CtemCase]]]:
    """Close the members of the other sensor states the silent sensor case follows; the ``(survivor, folded)`` cases.

    A device is matched on its one inventory asset, never on a doubt. A case left with no open member folds.
    """
    silent = next((c for c in cases if case_keys.is_silent_sensor_case(c)), None)
    others = [c for c in cases if (c.keys or [""])[0] in case_keys.SENSOR_STATE_CONTROLS]
    folds: list[tuple[CtemCase, list[CtemCase]]] = []
    if silent is None or not others:
        return folds
    devices = await case_devices.case_devices(db, silent)
    followed = {devices.asset_of(signal.id) for _issue, signal in devices.open_signals()} - {None}
    for case in others:
        theirs = await case_devices.case_devices(db, case)
        same = [issue for issue, signal in theirs.open_signals() if theirs.asset_of(signal.id) in followed]
        if not same:
            continue
        try:
            async with db.begin_nested():
                for issue in same:
                    issue.open = False
                    db.add(
                        case_events.case_event(
                            case.id,
                            SYSTEM_ACTOR,
                            "issue_closed",
                            now,
                            issue=f"{issue.source}:{issue.external_id}",
                            reason=f"{FOLLOWED} case {silent.id}",
                        )
                    )
                await db.flush()
                if any(member.open for member in theirs.members):
                    continue
                survivor, gone = survivor_first([silent, case])
                if not await case_fold.fold_cases(db, organization_id, vertical, survivor, [gone], MERGE_REASON, now):
                    raise RuntimeError("the fold failed")
                await adopt(db, survivor, now=now)
        except Exception:
            logger.warning(
                "CTEM case %s not folded with the silent sensors; the next sweep retries", case.id, exc_info=True
            )
            continue
        folds.append((survivor, [gone]))
        silent = survivor
    return folds
