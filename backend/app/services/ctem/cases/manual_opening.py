# SPDX-License-Identifier: Apache-2.0

"""A person opens cases by hand: from signals, or from what no source reported (#7337).

Both go through :func:`~app.services.ctem.cases.case_open.open_from_signal`, so a case opened by hand is a case
like any other: one per fix, joined when an open one already covers it. What no source reported is recorded as a
manual signal first: a case with no signal is a case nobody can see.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAsset
from app.services.ctem.cases import case_open, case_topics, signal_record, stale_computers
from app.services.ctem.cases.case_severity import DEFAULT_SLA_HOURS
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import (
    fix_resolution,
    open_cases,
    opening_pause,
    pending_events,
    person_choice,
    scope_gate_store,
)
from app.services.ctem.signals import signals as ctem_signals

logger = logging.getLogger(__name__)

#: The signals one request opens cases from; the dialog says it before asking (OpenCaseDialog.tsx SIGNALS_MAX).
MAX_SIGNALS = 100
#: The assets a case opened from nothing names.
MAX_ASSETS = 50

#: What a pause answers, in the preview, the API and the dialog.
PAUSED_MESSAGE = "Case opening is paused by an administrator. Nothing was opened."
ACCEPTED_MESSAGE = "This risk is already accepted. Open the accepted risk to change that decision."


class OpeningPausedError(Exception):
    """An administrator paused case opening: a person opens nothing either."""


class UnknownObjectError(Exception):
    """A signal or an asset the caller names does not exist, or the caller cannot see it."""


@dataclass
class Refused:
    """A signal that opened no case, and why (:mod:`app.services.ctem.scoping.person_choice`)."""

    signal_id: uuid.UUID
    label: str
    code: str
    case_id: uuid.UUID | None = None


@dataclass
class Opening:
    """What one request opened: the cases, each with its signals, and the signals that opened none."""

    #: Case id -> the signals it took, in the order they were opened.
    taken: dict[uuid.UUID, list[uuid.UUID]] = field(default_factory=dict)
    #: The ids of the cases this request created; any other one was open already.
    created: set[uuid.UUID] = field(default_factory=set)
    refused: list[Refused] = field(default_factory=list)


def _label(signal: CtemSignal) -> str:
    return signal.subject_label or signal.subject_ref


async def _sla_hours(db: AsyncSession, organization_id: uuid.UUID, severity: str) -> int:
    """The hours the organization's policy gives *severity*, else the default ones."""
    from app.services.organization import profile as org_context

    _version, profile = await org_context.current_profile(db, organization_id)
    policy = getattr(getattr(profile, "prioritization_policy", None), "sla_hours", None)
    return int(getattr(policy, severity.lower(), None) or DEFAULT_SLA_HOURS[severity])


async def _locked_signals(
    db: AsyncSession, organization_id: uuid.UUID, signal_ids: Sequence[uuid.UUID], *, reader: str | None
) -> list[CtemSignal]:
    """The signals named, locked; :class:`UnknownObjectError` when one is not there for *reader*.

    The lock makes a request sent twice wait for the first one: it then finds the signals in their case.
    """
    query = select(CtemSignal).where(CtemSignal.organization_id == organization_id, CtemSignal.id.in_(signal_ids))
    if reader is not None:
        query = query.where(CtemSignal.recorded_by == reader)
    rows = (
        (await db.execute(query.order_by(CtemSignal.id).with_for_update().execution_options(populate_existing=True)))
        .scalars()
        .all()
    )
    if len(rows) != len(signal_ids):
        raise UnknownObjectError("Signal not found")
    return list(rows)


async def _case_of(db: AsyncSession, signal: CtemSignal) -> CtemCase | None:
    return await db.get(CtemCase, signal.case_id) if signal.case_id is not None else None


async def _open_one(
    db: AsyncSession,
    signal: CtemSignal,
    choice: person_choice.PersonChoice,
    *,
    vertical: str,
    severity: str | None,
    events: pending_events.PendingEvents,
    now: datetime,
    done: Opening,
) -> None:
    """Open or join the case of one signal, or add why not to *done*, the signal then left as it was."""
    signal_id, label, held_in = signal.id, _label(signal), signal.case_id
    if signal.state == "case_opened":
        if signal.case_id in done.taken:
            done.taken[signal.case_id].append(signal_id)
        else:
            done.refused.append(Refused(signal_id, label, person_choice.IN_CASE, signal.case_id))
        return
    given = (signal.decision or {}).get("severity")
    level = severity or (given if given in DEFAULT_SLA_HOURS else person_choice.DEFAULT_SEVERITY)
    hours = await _sla_hours(db, signal.organization_id, level)
    items, frames = len(events.items), len(events.frames)
    choice.refused = None
    savepoint = await db.begin_nested()
    signal.decision = person_choice.choice_record(signal, choice, severity=level, sla_hours=hours, at=now)
    signal.state = "confirmed"
    case = await case_open.open_from_signal(db, signal, vertical=vertical, events=events, now=now, by=choice)
    if case is None:
        await savepoint.rollback()
        del events.items[items:]
        del events.frames[frames:]
        done.refused.append(Refused(signal_id, label, choice.refused or person_choice.IN_CASE, held_in))
        return
    if any(name == case_topics.CASE_OPENED for name, _data, _id in events.items[items:]):
        done.created.add(case.id)
    if case.id not in done.created:
        signal.decision = person_choice.joined_record(signal.decision or {}, choice)
    await savepoint.commit()
    done.taken.setdefault(case.id, []).append(signal_id)


async def open_from_signals(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    vertical: str,
    signal_ids: Sequence[uuid.UUID],
    choice: person_choice.PersonChoice,
    reader: str | None,
    events: pending_events.PendingEvents,
    now: datetime | None = None,
) -> Opening:
    """Open the cases of *signal_ids* for a person, one per fix. The caller commits, or rolls back for a preview."""
    if not await opening_pause.is_on(db, vertical):
        raise OpeningPausedError(PAUSED_MESSAGE)
    at = now or datetime.now(UTC)
    rows = await _locked_signals(db, organization_id, list(dict.fromkeys(signal_ids)), reader=reader)
    done = Opening()
    await _hold_fixes(db, organization_id, vertical, rows)
    for signal in sorted(rows, key=lambda s: (fix_resolution.fix_of(s).key, str(s.id))):
        await _open_one(db, signal, choice, vertical=vertical, severity=None, events=events, now=at, done=done)
    return done


async def _hold_fixes(db: AsyncSession, organization_id: uuid.UUID, vertical: str, rows: Sequence[CtemSignal]) -> None:
    """Take the locks of every fix of *rows* before the first case opens, families first, as one opening does.

    In one order: a signal may hold two keys, its update and its flaw (#7356), so two people whose signals share some
    of them would else wait for each other.
    """
    fixes = [fix_resolution.fix_of(signal) for signal in rows]
    families = sorted({fix.family for fix in fixes if fix.family})
    keys = sorted({case_keys.canonical_key(key) for fix in fixes for key in (fix.key, *fix.extra_keys)})
    # #7440: then the silent computers, as one opening does.
    silent = [await stale_computers.computer_of(db, signal) for signal in rows]
    computers = sorted({key for computer in silent if computer is not None for key in computer.lock_keys})
    for key in (*families, *keys, *computers):
        await open_cases.hold_key_lock(db, organization_id, vertical, key)


async def _assets(db: AsyncSession, organization_id: uuid.UUID, asset_ids: Sequence[uuid.UUID]) -> list[str]:
    rows = await db.execute(
        select(OrganizationAsset.id, OrganizationAsset.name).where(
            OrganizationAsset.organization_id == organization_id, OrganizationAsset.id.in_(asset_ids)
        )
    )
    names = {row.id: str(row.name) for row in rows}
    if any(asset_id not in names for asset_id in asset_ids):
        raise UnknownObjectError("Asset not found")
    return [names[asset_id] for asset_id in asset_ids]


async def _free_key(db: AsyncSession, organization_id: uuid.UUID, recorder: str, base: str) -> str:
    """*base*, or a key of its own once the case opened under it is closed: the same finding is then a new case."""
    key = base
    while True:
        held = (
            await db.execute(
                select(CtemCase.id, CtemCase.state)
                .join(CtemSignal, CtemSignal.case_id == CtemCase.id)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.recorded_by == recorder,
                    CtemSignal.dedupe_key == key,
                )
            )
        ).first()
        if held is None or held.state in OPEN_STATES:
            return key
        key = f"{base}:{held.id}"


async def open_from_nothing(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    vertical: str,
    title: str,
    severity: str,
    asset_ids: Sequence[uuid.UUID],
    choice: person_choice.PersonChoice,
    events: pending_events.PendingEvents,
    now: datetime | None = None,
) -> Opening:
    """Record what a person reports as a manual signal, then open its case. The caller commits.

    The same title on the same assets is the same fix: sent twice, it is one case.
    """
    if not await opening_pause.is_on(db, vertical):
        raise OpeningPausedError(PAUSED_MESSAGE)
    at = now or datetime.now(UTC)
    wanted = list(dict.fromkeys(asset_ids))
    names = await _assets(db, organization_id, wanted)
    digest = hashlib.sha256("|".join([case_keys.norm(title), *sorted(map(str, wanted))]).encode()).hexdigest()[:24]
    row, created = await signal_record.record_signal(
        db,
        organization_id=organization_id,
        signal=ctem_signals.SignalInput(
            trigger_path="new_exposure",
            lens="inside",
            source_provider="manual",
            subject_kind="asset" if names else "third_party",
            subject_ref=names[0] if names else title,
            subject_label=title,
            evidence={
                "title": title,
                "summary": choice.reason,
                "assets": names,
                "case_fix": {"key": f"manual:person/{digest}", "kind": "manual", "title": title},
            },
            dedupe_key=await _free_key(db, organization_id, choice.user_id, f"new_exposure:manual:{digest}"),
        ),
        recorded_via="api",
        recorded_by=choice.user_id,
        now=at,
    )
    done = Opening()
    if created:
        await _match_inventory(db, row)
        decision = dict(row.decision or {})
        reconcile = dict(decision.get("reconcile") or {})
        # The assets the person named are the case's, whatever the inventory match made of them.
        reconcile["assets"] = list(dict.fromkeys([*names, *(reconcile.get("assets") or [])]))
        row.decision = {**decision, "reconcile": reconcile}
    elif (case := await _case_of(db, row)) is not None and case.state in OPEN_STATES:
        done.taken[case.id] = [row.id]
        return done
    await _open_one(db, row, choice, vertical=vertical, severity=severity, events=events, now=at, done=done)
    return done


async def _match_inventory(db: AsyncSession, row: CtemSignal) -> None:
    """The gate's reading of the assets (their groups, primary assets and scenarios), kept with the choice.

    A reading that fails leaves the assets as the person named them: it never refuses the case.
    """
    signal_id = row.id
    try:
        async with db.begin_nested():
            await scope_gate_store.evaluate(db, row, remote_reads=False)
    except Exception:
        logger.warning("CTEM manual signal %s: the inventory was not matched", signal_id, exc_info=True)
        await db.refresh(row)


async def cases_of(db: AsyncSession, done: Opening) -> list[dict[str, Any]]:
    """The cases of *done* as the request answers them, read back once every signal is placed."""
    if not done.taken:
        return []
    await db.flush()
    rows = await db.execute(
        select(CtemCase.id, CtemCase.title, CtemCase.severity).where(CtemCase.id.in_(done.taken)).order_by(CtemCase.id)
    )
    found = {row.id: row for row in rows}
    return [
        {
            "id": str(case_id),
            "title": found[case_id].title,
            "severity": found[case_id].severity,
            "created": case_id in done.created,
            "signal_ids": [str(s) for s in signal_ids],
        }
        for case_id, signal_ids in done.taken.items()
    ]
