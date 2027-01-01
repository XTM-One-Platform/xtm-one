# SPDX-License-Identifier: Apache-2.0

"""The cases on one control and how they fold."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_fold, case_locks, control_members, decision_titles, first_measurement
from app.services.ctem.core import clock
from app.services.ctem.core.deadline import past_deadline
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import case_fix, control_signals, pending_events
from app.services.ctem.scoping import open_cases as ctem_open_cases

logger = logging.getLogger(__name__)


def is_device_control_case(case: Any) -> bool:
    """Whether *case* is a control case keyed on a device alone (``restore_control:asset/`` keys only, #5584)."""
    keys = list(getattr(case, "keys", None) or [])
    return (
        getattr(case, "remediation_kind", None) == "restore_control"
        and bool(keys)
        and all(str(k).startswith(control_signals.PER_ASSET_CONTROL_PREFIX) for k in keys)
        and not first_measurement.is_first_measurement_case(case)
    )


async def fold_device_controls(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    cases: list[CtemCase],
    *,
    events: pending_events.PendingEvents | None,
    now: datetime,
    deadline: float | None,
    fold_counts: dict[str, int] | None,
) -> int | None:
    """The #5584 control folds of one organization's open cases; how many cases folded, re-keyed or changed devices.

    ``None`` when the deadline passed before a fold (the folds left wait for the next sweep). A fold
    with no other case (a lone per-device case, #5584 reopen) re-keys and retitles the case on its
    control or fix: the devices failing that control join it as their signals arrive, by the key.
    After every fold or re-key the case's open remediation card is superseded and the loop asked
    once for one card naming every member device (:func:`supersede_after_fold`); an answered card
    and an accepted-risk case are never touched. A case whose control read only took devices out asks the
    loop only when it has an open remediation card, which still names them (#7550).
    """
    devices = [c for c in cases if is_device_control_case(c)]
    controls = await _device_control_case_reads(db, devices) if devices else {}
    done = 0
    seen: set[uuid.UUID] = set()
    for survivor, others, fix in device_control_folds(cases, controls):
        if past_deadline(deadline):
            return None
        rekey = is_device_control_case(survivor)
        if others and not await case_fold.fold_keeping_urgency(
            db, organization_id, vertical, survivor, others, CONTROL_MERGE_REASON, now
        ):
            continue
        if rekey:
            # No open case of the control: the oldest per-device case becomes it, its device keys kept.
            await ctem_open_cases.hold_key_lock(db, organization_id, vertical, fix.key)
            if not others and not await case_locks.held_for_rekey(db, survivor):
                continue
            survivor.keys = [fix.key, *(k for k in survivor.keys or [] if k != fix.key)]
            old = survivor.title or ""
            survivor.title = fix.title

            await decision_titles.refresh_open_decisions(db, survivor.id, old, fix.title)
            db.add(
                case_events.case_event(
                    survivor.id,
                    SYSTEM_ACTOR,
                    "note",
                    now,
                    to_value=fix.key[: case_events.COLUMN_MAX],
                    reason=f"{CONTROL_REKEY_REASON}: {old[:200]} -> {fix.title}",
                )
            )
        seen.add(survivor.id)
        loose = await control_members.join_loose_control_signals(
            db, organization_id, survivor, fix, events=events, now=now
        )
        moves = await control_members.record_control_members(db, survivor, fix, now=now, deadline=deadline)
        moves = replace(moves, joined=moves.joined + len(loose))
        await case_fold.supersede_after_fold(db, survivor, len(others), events, now, fold_counts, moved=moves.words())
        done += len(others) or 1
        logger.info(
            "CTEM case %s took %s per-device control case(s) of its control%s (#5584)",
            survivor.id,
            len(others),
            ", re-keyed on it" if rekey else "",
        )
        if events is not None:
            events.verticals.add(vertical)
            events.frame(survivor, "merge", now)
    # #5584 review: a case already keyed on its control (re-keyed by an earlier build, or opened on the
    # key) is never a fold candidate; its reading's devices are recorded here, every sweep, until all
    # are members (each pass adds at most CONTROL_MEMBERS_PER_FOLD, a recorded device is skipped).
    for case in cases:
        if case.id in seen:
            continue
        key = control_case_key(case)
        if key is None:
            continue
        if past_deadline(deadline):
            return None
        fix = case_fix.CaseFix(key=key, kind=case.remediation_kind, title=case.title or "")
        moves = await control_members.record_control_members(db, case, fix, now=now, deadline=deadline)
        if not moves.total:
            continue
        await case_fold.supersede_after_fold(
            db, case, 0, events, now, fold_counts, moved=moves.words(), only_open=not moves.came
        )
        done += 1
        logger.info("CTEM case %s: %s on its control reading (#5584)", case.id, moves.words())
        if events is not None:
            events.verticals.add(vertical)
            events.frame(case, "merge", now)
    return done


def control_case_key(case: Any) -> str | None:
    """The control or fleet-wide fix key an open control case is keyed on, else ``None`` (#5584 review, pure).

    The case of the silent sensors (#7319) answers its own key: the reads of its controls list its devices.
    """
    if case_keys.is_silent_sensor_case(case):
        return case_keys.SILENT_SENSOR_KEY
    if getattr(case, "remediation_kind", None) != "restore_control" or first_measurement.is_first_measurement_case(
        case
    ):
        return None
    for key in getattr(case, "keys", None) or []:
        if str(key).startswith((control_signals.CONTROL_KEY_PREFIX, control_signals.CONTROL_FIX_KEY_PREFIX)):
            return str(key)
    return None


#: Why the sweep folded a per-device control case into the case of its control or fix (#5584).
CONTROL_MERGE_REASON = "per-device control case of the same control (#5584)"


#: The history note of a per-device control case re-keyed on its control or fix (#5584 reopen).
CONTROL_REKEY_REASON = "re-keyed from one device to its control or fleet-wide fix (#5584)"


#: #5584 reopen: the case history kinds whose text may name the control of a per-device case.
_CONTROL_EVENT_KINDS: tuple[str, ...] = ("side_finding", "note", "signal", "created")


async def _device_control_case_reads(db: AsyncSession, cases: list[CtemCase]) -> dict[uuid.UUID, case_fix.CaseFix]:
    """``{case id: fix}``: the one control fix the signals of a per-device control case name (#5584).

    A signal naming none (:func:`control_fix_of`) is left out (#5584 reopen: the expiry signal of the
    device names no check, its reading does); two signals naming different ones leave the case
    absent. A case whose signals name none reads its control from the text of its history (a side
    finding, a note, the opening reason: :data:`_CONTROL_EVENT_KINDS`), the same way, one control only.
    """
    if not cases:
        return {}
    from types import SimpleNamespace

    rows = (
        await db.execute(
            select(CtemSignal.case_id, CtemSignal.trigger_path, CtemSignal.evidence).where(
                CtemSignal.case_id.in_([c.id for c in cases])
            )
        )
    ).all()
    fixes: dict[uuid.UUID, list[case_fix.CaseFix]] = {}
    for case_id, path, evidence in rows:
        fix = control_signals.control_fix_of(SimpleNamespace(trigger_path=path, evidence=evidence))
        if fix is not None:
            fixes.setdefault(case_id, []).append(fix)
    unnamed = [c.id for c in cases if c.id not in fixes]
    if unnamed:
        events = (
            await db.execute(
                select(CtemCaseEvent.case_id, CtemCaseEvent.reason, CtemCaseEvent.evidence).where(
                    CtemCaseEvent.case_id.in_(unnamed), CtemCaseEvent.kind.in_(_CONTROL_EVENT_KINDS)
                )
            )
        ).all()
        for case_id, reason, evidence in events:
            fix = control_fix_of_text(reason, evidence)
            if fix is not None:
                fixes.setdefault(case_id, []).append(fix)
    return {case_id: named[0] for case_id, named in fixes.items() if len({f.key for f in named}) == 1}


def control_fix_of_text(*texts: Any) -> case_fix.CaseFix | None:
    """The control fix the text of a case history event names, ``None`` when none (#5584 reopen, pure).

    A side finding event holds its finding as JSON (its evidence then reads as for a signal); any
    other text is read for a Defender configuration id (``scid-NNNN``) alone.
    """
    from types import SimpleNamespace

    for value in texts:
        if not value:
            continue
        evidence: Any = value
        if isinstance(value, str) and value.lstrip().startswith("{"):
            try:
                data = json.loads(value)
            except ValueError:
                data = None
            if isinstance(data, dict):
                evidence = data.get("evidence") if isinstance(data.get("evidence"), dict) else data
        if not isinstance(evidence, dict):
            evidence = {"summary": evidence}
        fix = control_signals.control_fix_of(SimpleNamespace(trigger_path="control_decay", evidence=evidence))
        if fix is not None:
            return fix
    return None


def device_control_folds(
    cases: list[Any], controls: dict[Any, case_fix.CaseFix]
) -> list[tuple[Any, list[Any], case_fix.CaseFix]]:
    """``(survivor, [per-device control cases], fix)`` the sweep folds (#5584, pure).

    A per-device control case (:func:`is_device_control_case`) whose signals name one control or fix
    (*controls*) joins the open case keyed on it (the oldest when several hold it). With none, the
    per-device cases of one control fold into the oldest, which the caller re-keys and retitles; a lone
    one is re-keyed alone (``others`` empty, #5584 reopen), so the next device failing the control
    joins it by its key instead of opening its own case.
    """

    def age(case: Any) -> tuple[datetime, str]:
        created = clock.as_utc(getattr(case, "created_at", None)) or datetime.max.replace(tzinfo=UTC)
        return created, str(case.id)

    ordered = sorted(cases, key=age)
    prefixes = (
        control_signals.CONTROL_KEY_PREFIX,
        control_signals.CONTROL_FIX_KEY_PREFIX,
        control_signals.CONTROL_SCENARIO_PREFIX,
    )
    by_key: dict[str, Any] = {}
    for case in ordered:
        for key in case.keys or []:
            if str(key).startswith(prefixes) or key == case_keys.SILENT_SENSOR_KEY:
                by_key.setdefault(case_keys.canonical_key(str(key)), case)
    groups: dict[str, list[Any]] = {}
    fix_of_key: dict[str, case_fix.CaseFix] = {}
    for case in ordered:
        fix = controls.get(case.id)
        if fix is None or not is_device_control_case(case):
            continue
        groups.setdefault(fix.key, []).append(case)
        fix_of_key.setdefault(fix.key, fix)
    folds: list[tuple[Any, list[Any], case_fix.CaseFix]] = []
    for key, devices in groups.items():
        target = by_key.get(case_keys.canonical_key(key))
        if target is not None:
            folds.append((target, devices, fix_of_key[key]))
        else:
            folds.append((devices[0], devices[1:], fix_of_key[key]))
    return folds
