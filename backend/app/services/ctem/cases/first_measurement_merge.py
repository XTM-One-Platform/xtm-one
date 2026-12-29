# SPDX-License-Identifier: Apache-2.0

"""Merging the first measurement cases."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_locks, case_merge, first_measurement, text_cut
from app.services.ctem.core import clock
from app.services.ctem.core.deadline import past_deadline
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.scoping import control_signals, pending_events
from app.services.ctem.scoping import open_cases as ctem_open_cases

if TYPE_CHECKING:
    from app.services.ctem.core.sweep_round import PassRun

logger = logging.getLogger(__name__)


#: Why the sweep folded a per-asset first-measurement case into its group case (#3202).
FIRST_MEASUREMENT_MERGE_REASON = "first measurements rolled up per group (#3202)"


#: Most per-asset first-measurement cases one sweep folds (#3202): the rest waits for the next sweep.
FIRST_MEASUREMENT_MERGE_BATCH = 500


async def merge_first_measurement_cases(
    db: AsyncSession,
    *,
    vertical: str,
    events: pending_events.PendingEvents | None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """Fold every open per-asset first-measurement case into its group's roll-up case (#3202); how many folded.

    The repair of the cases opened before the roll-up: each open ``control_decay`` case
    titled as a first measurement and keyed per asset is grouped by its never-measured
    signal (:func:`first_measurement_group`). The group's open roll-up case takes it
    (``case_merge.merge_cases``: keys, members, history and signals move, a system
    ``merge`` event, no notification); with none, the oldest per-asset case of the group
    becomes the roll-up. The per-asset keys are dropped from the roll-up, so a later
    ``expired`` or ``attested_only`` signal of one asset opens its own case. Idempotent:
    a second sweep finds no per-asset first-measurement case. The caller commits.
    """
    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical,
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.demo.is_(False),
                    CtemCase.trigger_path == "control_decay",
                )
            )
        )
        .scalars()
        .all()
    )
    rows = [c for c in rows if first_measurement.is_first_measurement_case(c)]
    if not rows:
        return 0
    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in rows])))).scalars().all()
    # The group of each case: the one most of its never-measured signals name today (#3202 reopened).
    votes: dict[uuid.UUID, dict[str, int]] = {}
    for signal in signals:
        evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
        if signal.case_id is not None and evidence.get("state") == control_signals.NEVER_MEASURED:
            tally = votes.setdefault(signal.case_id, {})
            group = control_signals.first_measurement_group(signal)
            tally[group] = tally.get(group, 0) + 1
    group_of = {case_id: max(sorted(tally), key=lambda g: tally[g]) for case_id, tally in votes.items()}

    def in_place(case: CtemCase) -> bool:
        group = group_of.get(case.id)
        return group is not None and control_signals.first_measurement_key(group) in (case.keys or [])

    # A roll-up already keyed on the group its signals name today is a survivor; every other
    # first-measurement case is folded: a per-asset case (before #3206), or a roll-up of a
    # group of one its own primary asset named (#3202 reopened) while untouched (new, no ticket).
    roll_ups: dict[tuple[uuid.UUID, str], CtemCase] = {}
    for case in rows:
        if in_place(case):
            roll_ups.setdefault((case.organization_id, control_signals.first_measurement_key(group_of[case.id])), case)
    per_asset = [
        c
        for c in rows
        if c.id in group_of
        and not in_place(c)
        and (
            not any(str(k).startswith(control_signals.FIRST_MEASUREMENT_PREFIX) for k in c.keys or [])
            or (c.state == "new" and not c.tickets)
        )
    ][:FIRST_MEASUREMENT_MERGE_BATCH]
    if not per_asset:
        return 0
    by_group: dict[tuple[uuid.UUID, str], list[CtemCase]] = {}
    for case in per_asset:
        by_group.setdefault((case.organization_id, group_of[case.id]), []).append(case)
    merged = 0
    for (organization_id, group), cases in by_group.items():
        if past_deadline(deadline):
            # #4094: the groups left wait for the next sweep.
            text_cut.mark_cut(run)
            break
        key = control_signals.first_measurement_key(group)
        cases.sort(key=lambda c: (clock.as_utc(c.created_at) or datetime.max.replace(tzinfo=UTC), str(c.id)))
        survivor = roll_ups.get((organization_id, key))
        others = cases if survivor is not None else cases[1:]
        survivor = survivor or cases[0]
        try:
            async with db.begin_nested():
                await ctem_open_cases.hold_key_lock(db, organization_id, vertical, key)
                if others:
                    await case_merge.merge_cases(
                        db,
                        organization_id=organization_id,
                        vertical=vertical,
                        target_id=survivor.id,
                        source_ids=[c.id for c in others],
                        actor=SYSTEM_ACTOR,
                        reason=FIRST_MEASUREMENT_MERGE_REASON,
                        now=now,
                    )
                elif not await case_locks.held_for_rekey(db, survivor):
                    continue
                # The per-asset keys and the keys of the groups folded away leave the roll-up.
                keys = [
                    k
                    for k in survivor.keys or []
                    if not str(k).startswith(
                        (control_signals.PER_ASSET_CONTROL_PREFIX, control_signals.FIRST_MEASUREMENT_PREFIX)
                    )
                ]
                survivor.keys = [key, *keys]
                await first_measurement.retitle_first_measurement(db, survivor, group)
        except Exception:
            logger.warning(
                "CTEM first-measurement cases of %s not rolled up; the next sweep retries", group, exc_info=True
            )
            continue
        roll_ups[(organization_id, key)] = survivor
        merged += len(others)
        if events is not None:
            events.verticals.add(vertical)
            events.frame(survivor, "merge", now)
    return merged
