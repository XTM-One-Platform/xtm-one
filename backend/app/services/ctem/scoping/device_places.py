# SPDX-License-Identifier: Apache-2.0

"""Where a device stands in a case."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets.settled_devices import devices_covered, named_devices
from app.services.ctem.core import system_actor
from app.services.ctem.risks.decision_subject import Decision, member_of
from app.services.ctem.scoping import accepted_sightings, fix_resolution
from app.services.ctem.scoping.decision_devices import (
    COMPARED,
    case_members,
    compares_devices,
    covered_record,
    members_about,
    recorded_member,
)
from app.services.ctem.signals import member_devices as ctem_member_devices
from app.services.ctem.signals import open_devices
from app.services.ctem.signals.case_link import COVERED_KIND

if TYPE_CHECKING:
    from app.services.ctem.signals.signals import SignalInput

logger = logging.getLogger(__name__)


async def place(
    db: AsyncSession,
    signal_id: uuid.UUID,
    case_id: uuid.UUID,
    held: Any,
    clean: SignalInput,
    *,
    at: datetime,
    claims: bool = False,
) -> ctem_member_devices.Placement | None:
    """Where the sighting *clean* of the signal *signal_id*, a member of *case_id*, goes; ``None``: as any other.

    *held* is the evidence of the signal; *claims*: the sighting is a changed claim, which takes the member out of a
    closed case (#6416). The caller holds the row lock. Reads nothing when both name the same.
    """
    if clean.subject_kind not in ctem_member_devices._SUBJECTS or ctem_member_devices._named(
        clean.evidence
    ) == ctem_member_devices._named(held or {}):
        return None
    state = await db.scalar(select(CtemCase.state).where(CtemCase.id == case_id))
    if state is None or (claims and state not in OPEN_STATES):
        return None
    case = await db.get(CtemCase, case_id)
    row = await db.get(CtemSignal, signal_id, populate_existing=True)
    if case is None or row is None or row.subject_kind not in ctem_member_devices._SUBJECTS:
        return None
    fix = fix_resolution.fix_of(row)
    if not compares_devices(row, fix.key):
        return None
    if state in OPEN_STATES:
        return await open_devices.place_open(db, row, clean, at=at)
    seen = named_devices(clean.subject_kind, clean.subject_ref, clean.evidence)
    known = named_devices(row.subject_kind, row.subject_ref, row.evidence, row.decision)
    event = await ctem_member_devices._record_of(db, case, row)
    owed = event is not None and event.to_value is None
    if owed and (record := recorded_member(event.evidence)) is not None:
        known = record.devices  # The member still names devices not compared.
    listed = {*known.names, *known.addresses, *known.ids}
    if listed.issuperset(seen.names) or ctem_member_devices._one_object(seen, known):
        return ctem_member_devices.Placement()
    same, apart = ctem_member_devices._remembered(event)
    unlisted = [n for n in seen.names if n not in listed and n not in same]
    unknown = [n for n in unlisted if n not in apart]
    if unknown:
        if event is None:
            event = CtemCaseEvent(
                case_id=case.id,
                actor=system_actor.SYSTEM_ACTOR,
                kind=COVERED_KIND,
                at=at,
                issue=f"signal:{row.id}",
                evidence=covered_record(member_of(row)),
            )
            db.add(event)
        members = (await case_members(db, [case])).get(case.id, [])
        about = members_about(row, Decision(case, {"members": members}), accepted_sightings.signal_sides(row, fix)[1])
        covered = await devices_covered(db, row.organization_id, seen, [[m.devices for m in about]])
        if covered is None:
            logger.info("CTEM #6728: sighting of signal %s waits, its devices not compared", row.id)
            event.to_value = None
            return ctem_member_devices.Placement(waiting=frozenset(unknown))
        same += [n for n, by in covered.items() if by and n not in listed and n not in same]
        apart += [n for n in unknown if not covered.get(n)]
        record = json.loads(event.evidence or "{}")
        event.evidence = json.dumps(
            {
                **record,
                "same": same[-ctem_member_devices._REMEMBERED :],
                "apart": apart[-ctem_member_devices._REMEMBERED :],
            }
        )
        event.to_value = None if owed else COMPARED
    if all(n in same for n in unlisted):
        return ctem_member_devices.Placement()
    logger.info("CTEM #6728: sighting of signal %s names a device closed case %s did not hold", row.id, case.id)
    evidence = ctem_member_devices.without(clean.evidence, {*listed, *same})
    return ctem_member_devices.Placement(
        own=replace(clean, evidence=evidence, dedupe_key=ctem_member_devices.own_key(row), legacy_dedupe_key=None)
    )
