# SPDX-License-Identifier: Apache-2.0

"""The passes that merge duplicate open cases."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import (
    case_fold,
    control_cases,
    decision_titles,
    patch_case_title,
    silent_sensor_cases,
    stale_computers,
    text_cut,
)
from app.services.ctem.cases import device_patch_folds as ctem_device_patch_folds
from app.services.ctem.core.deadline import past_deadline
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import fix_resolution, pending_events

if TYPE_CHECKING:
    from app.services.ctem.core.sweep_round import PassRun

logger = logging.getLogger(__name__)


#: Why the sweep folded an open case into another one (#2558).
DUPLICATE_MERGE_REASON = "duplicate open case of the same fix (#2558)"


async def merge_open_duplicates(
    db: AsyncSession,
    *,
    vertical: str,
    events: pending_events.PendingEvents | None,
    now: datetime | None = None,
    deadline: float | None = None,
    fold_counts: dict[str, int] | None = None,
    run: PassRun | None = None,
) -> int:
    """Fold every open case of a fix another open case already holds into the oldest one; how many folded (#2558).

    The repair of the cases two concurrent openings wrote before the key lock
    (:func:`hold_key_lock`): ``case_merge.merge_cases`` moves the keys, members,
    history and signals to the survivor, which keeps its state, owner and SLA, and
    records a system ``merge`` event. The caller commits.

    #6408: a merged duplicate that was waiting for a decision loses its card with the merge, so the
    survivor's open remediation decisions are superseded and its loop asked again
    (:func:`supersede_after_fold`), never a bare cancel.

    #5409: then an open per-device patch case (``patch:asset/...`` keys only) whose signals name exactly
    one CVE is folded into the open patch case of that CVE (or, with none, the per-device cases of one
    CVE into the oldest, re-keyed on the CVE); the most urgent severity and the earliest SLA are kept,
    and the tickets follow ``merge_cases``, so one CVE holds one ticket.

    #5558: last, an open per-device patch case whose signals name two CVEs or more and one common
    named fix (:func:`device_fix_of`) is folded into the open case of that fix (or, with none, the
    per-device cases of one fix into the oldest, re-keyed and retitled on the fix), the same way.

    #5572: after each per-device patch fold the survivor's open remediation decisions are superseded
    and the loop asked again (:func:`supersede_after_fold`), so one card names every member device;
    *fold_counts*, when given, receives the cards superseded and the loop requests written.
    """
    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    by_org: dict[uuid.UUID, list[CtemCase]] = {}
    for case in rows:
        by_org.setdefault(case.organization_id, []).append(case)
    merged = 0
    for organization_id, cases in by_org.items():
        gone: set[uuid.UUID] = set()
        # #7440: two computers of one name are two cases, one computer under two names is one.
        groups = await stale_computers.sweep_groups(db, organization_id, cases, case_fold.duplicate_groups(cases))
        for group, one_computer in groups:
            if past_deadline(deadline):
                # #4094: the groups left wait for the next sweep.
                text_cut.mark_cut(run)
                return merged
            # #7319: the case of the silent sensors is the one with the approved repair or the ticket, else the oldest.
            silent = case_keys.is_silent_sensor_case(group[0])
            survivor, *others = silent_sensor_cases.survivor_first(group) if silent else group
            before = await silent_sensor_cases.open_devices(db, survivor) if silent else set()
            # #6408: read before the fold removes them: a merged case waiting for a decision has its card
            # cancelled by the merge, so the survivor's loop is asked to decide again for the moved members.
            waiting = [c for c in others if getattr(c, "state", None) == "waiting_decision"]
            reason = stale_computers.MERGE_REASON if one_computer else DUPLICATE_MERGE_REASON
            if not await case_fold.fold_cases(db, organization_id, vertical, survivor, others, reason, now):
                continue
            gone.update(c.id for c in others)
            merged += len(others)
            logger.info("CTEM case %s took %s duplicate open case(s) of its fix", survivor.id, len(others))
            if silent:
                await silent_sensor_cases.adopt(db, survivor, now=now)
                if await silent_sensor_cases.open_devices(db, survivor) <= before:
                    waiting = []  # the fold adds no device: nothing to decide again
            if one_computer:
                waiting = []  # #7440: the same computer: the survivor's own decision stands
            if waiting:
                await case_fold.supersede_after_fold(
                    db, survivor, len(others), events, now, fold_counts, note=case_fold.duplicate_refile_note(waiting)
                )
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        for case in [c for c in cases if c.id not in gone and case_keys.is_silent_sensor_case(c)]:
            await silent_sensor_cases.adopt_alone(db, case, now=now)
        for survivor, others in await silent_sensor_cases.fold_sensor_states(
            db, organization_id, vertical, [c for c in cases if c.id not in gone], now=now
        ):
            gone.update(c.id for c in others)
            merged += len(others)
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        # #5409: an open per-device patch case whose only relevant CVE has an open patch case is folded into it.
        # #5606: a CVE scoping placed below the bar is never a fold target, and a survivor an earlier sweep
        # re-keyed on one is folded again; the CVEs a device's other signals name count too.
        left = [c for c in cases if c.id not in gone]
        below_bar = await ctem_device_patch_folds.below_bar_cves(db, organization_id, vertical)
        candidates = [c for c in left if ctem_device_patch_folds.fold_candidate(c, below_bar)]
        device_cves, device_fixes = await ctem_device_patch_folds.device_patch_case_reads(db, candidates)
        related, related_fixes, kev = await ctem_device_patch_folds.device_related_reads(db, candidates)
        for case in candidates:
            own = device_cves.get(case.id) or []
            if not ctem_device_patch_folds.relevant_cves(own, below_bar) and related.get(case.id):
                device_cves[case.id] = list(dict.fromkeys([*own, *related[case.id]]))
            if case.id not in device_fixes and case.id in related_fixes:
                device_fixes[case.id] = related_fixes[case.id]
        for survivor, others, cve in ctem_device_patch_folds.device_patch_folds(left, device_cves, below_bar, kev):
            if past_deadline(deadline):
                text_cut.mark_cut(run)
                return merged
            rekey = ctem_device_patch_folds.fold_candidate(survivor, below_bar)
            if not await case_fold.fold_keeping_urgency(
                db, organization_id, vertical, survivor, others, DEVICE_MERGE_REASON, now
            ):
                continue
            gone.update(c.id for c in others)
            if rekey:
                # No open case of the CVE: the oldest per-device case becomes it, its device keys kept as aliases.
                key = pending_events.bounded_key(f"patch:vulnerability/{cve.lower()}")
                rest = drop_below_bar_keys([k for k in survivor.keys or [] if k != key], below_bar)
                survivor.keys = [key, *rest]
                survivor.title = f"Patch {cve}"[: case_events.COLUMN_MAX]
                case_fold.note_rekeyed_cves(db, survivor, [cve], kev, now)
                # #5640: the rekeyed survivor names its devices too, once its title is a rule's again.

                await patch_case_title.retitle_patch_case(db, survivor, now=now)
            await case_fold.supersede_after_fold(db, survivor, len(others), events, now, fold_counts)
            merged += len(others)
            logger.info("CTEM case %s took %s per-device patch case(s) of its CVE", survivor.id, len(others))
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        # #5606: single-CVE cases (CVE-keyed included) one named fix closes become one case of that fix.
        left = [c for c in cases if c.id not in gone]
        single = [c for c in left if ctem_device_patch_folds.is_single_cve_case(c) is not None]
        fix_cases = [c for c in left if any(str(k).startswith(fix_resolution.FIX_KEY_PREFIX) for k in c.keys or [])]
        # A fold needs two cases of one fix: one single-CVE case alone with no fix case reads nothing.
        case_fixes = (
            await ctem_device_patch_folds.cve_case_fix_reads(db, single)
            if len(single) + len(fix_cases) > 1 and single
            else {}
        )
        for survivor, others, fix in ctem_device_patch_folds.cve_fix_folds(left, case_fixes, below_bar):
            if past_deadline(deadline):
                text_cut.mark_cut(run)
                return merged
            rekey = fix.key not in (survivor.keys or [])
            if not await case_fold.fold_keeping_urgency(
                db, organization_id, vertical, survivor, others, CVE_FIX_MERGE_REASON, now
            ):
                continue
            gone.update(c.id for c in others)
            if rekey:
                survivor.keys = [fix.key, *(k for k in survivor.keys or [] if k != fix.key)]
                old = survivor.title or ""
                survivor.title = fix.title

                await decision_titles.refresh_open_decisions(db, survivor.id, old, fix.title)
            await case_fold.supersede_after_fold(db, survivor, len(others), events, now, fold_counts)
            merged += len(others)
            logger.info("CTEM case %s took %s single-CVE case(s) of its fix (#5606)", survivor.id, len(others))
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        # #5558: an open per-device patch case of several CVEs closed by one named fix joins that fix's case.
        left = [c for c in cases if c.id not in gone]
        for survivor, others, fix in ctem_device_patch_folds.device_fix_folds(
            left, device_cves, device_fixes, below_bar
        ):
            if past_deadline(deadline):
                text_cut.mark_cut(run)
                return merged
            rekey = ctem_device_patch_folds.fold_candidate(survivor, below_bar)
            if not await case_fold.fold_keeping_urgency(
                db, organization_id, vertical, survivor, others, FIX_MERGE_REASON, now
            ):
                continue
            if rekey:
                # No open case of the fix: the oldest per-device case becomes it, its device keys kept as aliases.
                rest = drop_below_bar_keys([k for k in survivor.keys or [] if k != fix.key], below_bar)
                survivor.keys = [fix.key, *rest]
                survivor.title = fix.title
            gone.update(c.id for c in others)
            await case_fold.supersede_after_fold(db, survivor, len(others), events, now, fold_counts)
            merged += len(others)
            logger.info("CTEM case %s took %s per-device patch case(s) of its fix", survivor.id, len(others))
            if events is not None:
                events.verticals.add(vertical)
                events.frame(survivor, "merge", now)
        # #5584: an open per-device control case joins the case of its control or fleet-wide fix.
        left = [c for c in cases if c.id not in gone]
        folded = await control_cases.fold_device_controls(
            db, organization_id, vertical, left, events=events, now=now, deadline=deadline, fold_counts=fold_counts
        )
        if folded is None:
            text_cut.mark_cut(run)
            return merged
        merged += folded
    return merged


async def merge_device_control_cases(
    db: AsyncSession,
    *,
    vertical: str,
    events: pending_events.PendingEvents | None,
    now: datetime | None = None,
    deadline: float | None = None,
    fold_counts: dict[str, int] | None = None,
) -> int:
    """Fold or re-key the open per-device control cases of *vertical* on their control (#5584 reopen).

    The control part of :func:`merge_open_duplicates` alone: the budgeted sweep runs it before its
    steps (:data:`~app.services.ctem.scheduling.case_sweep.CONTROL_FOLD_SECONDS`), so a sweep that stops partial at its deadline still brings
    the per-device control cases onto their control case; a deadline hit leaves the rest to the next
    sweep, which runs it first again. Answers how many cases were folded or re-keyed. The caller commits.
    """
    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    by_org: dict[uuid.UUID, list[CtemCase]] = {}
    for case in rows:
        by_org.setdefault(case.organization_id, []).append(case)
    done = 0
    for organization_id, cases in by_org.items():
        if not any(control_cases.is_device_control_case(c) or control_cases.control_case_key(c) for c in cases):
            continue
        folded = await control_cases.fold_device_controls(
            db, organization_id, vertical, cases, events=events, now=now, deadline=deadline, fold_counts=fold_counts
        )
        if folded is None:
            break
        done += folded
    return done


#: Why the sweep folded a per-device patch case into the patch case of its CVE (#5409).
DEVICE_MERGE_REASON = "per-device patch case of the same CVE (#5409)"


#: Why the sweep folded a per-device patch case into the case of the one fix its CVEs share (#5558).
FIX_MERGE_REASON = "per-device patch case of the same fix (#5558)"


def drop_below_bar_keys(
    keys: list[str], below_bar: frozenset[str] | set[str], keep: set[str] | None = None
) -> list[str]:
    """*keys* without the ``patch:vulnerability`` keys of a below-bar CVE, except those in *keep* (#5606, pure)."""
    kept = keep or set()
    return [k for k in keys if k in kept or (case_keys.cve_of_key(k) or "") not in below_bar]


#: Why the sweep folded a single-CVE case into the case of the one fix it shares with others (#5606).
CVE_FIX_MERGE_REASON = "single-CVE patch case of the same fix (#5606)"
