# SPDX-License-Identifier: Apache-2.0

"""Settling and merging the sensor coverage cases."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import case_devices
from app.services.ctem.cases import (
    case_locks,
    case_merge,
    case_title_count,
    coverage_case,
    coverage_titles,
    first_measurement,
    text_cut,
)
from app.services.ctem.core import clock
from app.services.ctem.core.deadline import past_deadline
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import coverage_causes, pending_events, scope_gate_store
from app.services.ctem.scoping import open_cases as ctem_open_cases

if TYPE_CHECKING:
    from app.services.ctem.assets.case_devices import CaseDevices, CaseSignal
    from app.services.ctem.core.sweep_round import PassRun

logger = logging.getLogger(__name__)


#: Why the sweep folded a per-device coverage case into its cause's case (#5587).
COVERAGE_MERGE_REASON = "blind spots rolled up per cause (#5587)"


#: Most per-device coverage cases one sweep folds (#5587): the rest waits for the next sweep.
COVERAGE_MERGE_BATCH = 500


#: #6497: why an earlier coverage member closed: a newer signal says the same of the same device.
REPLACED_BY_NEWER_READING = "replaced by a newer reading of the same device"


#: #5600: the gate states of a blind-spot signal still waiting for a case (no case id yet).
WAITING_SIGNAL_STATES: tuple[str, ...] = ("new", "confirmed", "to_validate", "watchlist")


#: #5600: why the waiting blind spots of a cause closed not relevant were set aside with it.
COVERAGE_CAUSE_CLOSED = "its coverage case was closed with no action"


#: #7548: the key a page words each reason from (``reason_params.why``).
SET_ASIDE_WHY: dict[str, str] = {
    COVERAGE_CAUSE_CLOSED: "case_closed",
    case_events.COVERED_BY_INVENTORY: "covered_by_inventory",
    case_events.VERSION_READ_BY_SOURCE: "version_read",
}


#: #7548: the case event of the waiting signals its close set aside: from the cause, to how many.
SIGNALS_SET_ASIDE = "signals_set_aside"


def _coverage_reading(signal: CaseSignal, devices: CaseDevices) -> tuple[str, tuple[str, ...]] | None:
    """The device and the cause a coverage member reports, ``None`` when either is not certain (#6497, #6682, pure).

    The device is the source's own asset ids, else the one inventory asset the signal is about for certain: two
    source records are two blind spots, each closed by its own id. The cause is :func:`coverage_cause`, else the
    path, source and state of a member of another kind (a control never measured), so two causes of one device
    never replace one another.
    """
    ids = signal.evidence.get("opencrq_asset_ids")
    own = sorted({str(i) for i in ids if i}) if isinstance(ids, list) else []
    asset = None if own else devices.asset_of(signal.id)
    if not own and asset is None:
        return None
    cause: tuple[str, ...] | None = coverage_causes.coverage_cause(signal)
    if cause is None:
        state = str(signal.evidence.get("state") or signal.evidence.get("detail") or "")
        if not state:
            return None
        cause = (str(signal.trigger_path or ""), case_keys.norm(signal.source_provider or ""), state)
    return f"source:{'|'.join(own)}" if own else f"inventory:{asset}", cause


def replace_earlier_readings(db: AsyncSession, case: CtemCase, devices: CaseDevices, *, now: datetime) -> int:
    """Close the earlier open members of each device and cause of a coverage roll-up (#6497); how many.

    A blind spot is keyed on the date of its last evidence, so one device raises a new signal each time
    that date moves. The newest reading stays the device's one open member; the earlier signals keep
    their case and the history says why each member closed. A member whose device or cause is not certain
    (:func:`_coverage_reading`) neither closes nor closes another.
    """
    oldest = datetime.min.replace(tzinfo=UTC)
    newest_first = sorted(
        devices.open_signals(),
        key=lambda m: (clock.as_utc(m[1].last_seen_at) or oldest, clock.as_utc(m[1].first_seen_at) or oldest, m[1].id),
        reverse=True,
    )
    held: set[tuple[str, tuple[str, ...]]] = set()
    closed = 0
    for issue, signal in newest_first:
        reading = _coverage_reading(signal, devices)
        if reading is None or reading not in held:
            if reading is not None:
                held.add(reading)
            continue
        issue.open = False
        closed += 1
        db.add(
            case_events.case_event(
                case.id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{issue.source}:{issue.external_id}",
                reason=REPLACED_BY_NEWER_READING,
            )
        )
    return closed


async def settle_coverage_case(db: AsyncSession, case: CtemCase, *, now: datetime) -> int:
    """Bring one coverage roll-up to one open member per device and cause, and its title to its devices.

    How many members closed (#6497, #6682). Any other case is left as is. The caller commits.
    """
    if coverage_case.cause_of_key(case.keys or []) is None:
        return 0

    devices = await case_devices.case_devices(db, case)
    closed = replace_earlier_readings(db, case, devices, now=now)
    await coverage_titles.retitle_coverage_cause(db, case, now=now, devices=devices)

    # #6683: a title someone set that ends with a device count follows the same count.
    await case_title_count.recount_title(db, case, now=now, devices=devices)
    return closed


async def coverage_case_ids(
    db: AsyncSession, *, organization_id: uuid.UUID, provider: str, after: uuid.UUID | None = None
) -> list[uuid.UUID]:
    """The open coverage roll-ups of *provider* past the case *after*, in id order."""
    query = select(CtemCase.id, CtemCase.keys).where(
        CtemCase.organization_id == organization_id,
        CtemCase.trigger_path == "blind_spot",
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.demo.is_(False),
    )
    if after is not None:
        query = query.where(CtemCase.id > after)
    rows = (await db.execute(query.order_by(CtemCase.id))).all()
    causes = ((case_id, coverage_case.cause_of_key(keys or [])) for case_id, keys in rows)
    source = case_keys.norm(provider)
    return [case_id for case_id, cause in causes if cause is not None and coverage_causes.source_of(cause[0]) == source]


async def settle_coverage_member(
    db: AsyncSession, case_id: uuid.UUID, *, events: pending_events.PendingEvents | None = None, now: datetime
) -> int:
    """Settle one open coverage roll-up (:func:`settle_coverage_case`), read locked; how many members closed."""
    case = await ctem_open_cases.locked_case(db, case_id)
    if case is None or case.state not in OPEN_STATES:
        return 0
    title = case.title
    replaced = await settle_coverage_case(db, case, now=now)
    if events is not None and (replaced or case.title != title):
        events.verticals.add(case.vertical)
        events.frame(case, "issue_closed", now)
    return replaced


async def settle_coverage_members(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
) -> int:
    """Settle every open coverage roll-up of *provider* (:func:`settle_coverage_case`); how many members closed.

    The repair of the cases that counted signals (#6497, #6682), with no new signal. A case never loses its last
    member here. Idempotent. The caller commits.
    """
    now = now or datetime.now(UTC)
    closed = 0
    for case_id in await coverage_case_ids(db, organization_id=organization_id, provider=provider):
        closed += await settle_coverage_member(db, case_id, events=events, now=now)
    return closed


async def settle_waiting_coverage(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    state: str,
    reason: str,
    asset_ids: set[str] | None = None,
    cause: tuple[str, str] | None = None,
    case_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> int:
    """Set aside the blind-spot signals of one cause still waiting for a case (#5600); how many.

    A waiting signal (a gate state, no case id) of the ``(provider, state)`` cause is moved to
    ``discarded`` with the platform's own record (#7548: *reason*, and *case_id* when a close did it), so no
    case-opening pass opens its case again; a restore decides it again. With *asset_ids*, only the signals whose
    measured assets are all among them; with *cause* (#7326), only those of that very cause, so a tenant's
    closed case never sets aside another tenant's blind spots. A signal already in a case is the case's to
    close. The caller commits.
    """
    now = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == provider,
                    CtemSignal.trigger_path == "blind_spot",
                    or_(
                        CtemSignal.dedupe_key.like(f"blind_spot:{provider}:asset:%:{state}:%"),
                        # #6393: the sensor-coverage pass keys ``blind_spot:<provider>:<cause>:<device>``.
                        CtemSignal.dedupe_key.like(f"blind_spot:{provider}:{state}:%"),
                    ),
                    CtemSignal.case_id.is_(None),
                    CtemSignal.state.in_(WAITING_SIGNAL_STATES),
                )
            )
        )
        .scalars()
        .all()
    )
    settled = 0
    for signal in rows:
        if cause is not None and coverage_causes.coverage_cause(signal) != cause:
            continue
        if asset_ids is not None:
            assets = first_measurement.first_measured_asset_ids(signal)
            if not assets or not set(assets) <= asset_ids:
                continue
        signal.decision = scope_gate_store.set_aside_record(
            signal, reason=reason, why=SET_ASIDE_WHY.get(reason), case_id=case_id, at=now
        )
        signal.state = "discarded"
        signal.updated_at = now
        settled += 1
    return settled


async def settle_waiting_of_closed_cause(db: AsyncSession, case: CtemCase, *, now: datetime) -> int:
    """#5600: a coverage roll-up a person closed with no action sets aside its cause's waiting blind spots; how many.

    The case history gives their number (#7548). Any other case is left as is (0), a stand-in without keys included.
    Never for an agent's own close: it read the devices of the case, not those still waiting.
    """
    cause = coverage_case.cause_of_key(getattr(case, "keys", None) or [])
    if cause is None:
        return 0
    settled = await settle_waiting_coverage(
        db,
        organization_id=case.organization_id,
        provider=coverage_causes.source_of(cause[0]),
        state=cause[1],
        reason=COVERAGE_CAUSE_CLOSED,
        cause=cause,
        case_id=case.id,
        now=now,
    )
    if settled:
        db.add(
            case_events.case_event(
                case.id,
                SYSTEM_ACTOR,
                SIGNALS_SET_ASIDE,
                now,
                from_value="/".join(cause)[: case_events.COLUMN_MAX],
                to_value=str(settled),
            )
        )
    return settled


async def merge_coverage_cases(
    db: AsyncSession,
    *,
    vertical: str,
    events: pending_events.PendingEvents | None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """Fold the per-device coverage cases into their cause's roll-up case (#5587); how many folded.

    The repair of the burst opened before the roll-up: every open ``blind_spot`` case whose
    signals all share one cause (:func:`coverage_cause`) and that carries no cause key yet is
    grouped by that cause. The cause's open roll-up case takes it (``merge_cases``: keys,
    members, history and signals move, its loop work cancelled, no notification); with none,
    the case holding the most signals becomes the roll-up (a case a person already folded the
    burst into by hand is kept, re-keyed and retitled). Idempotent: a second sweep finds no case
    without its cause key. The caller commits.
    """
    now = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical,
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.demo.is_(False),
                    CtemCase.trigger_path == "blind_spot",
                )
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return 0
    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in rows])))).scalars().all()
    causes: dict[uuid.UUID, set[tuple[str, str] | None]] = {}
    held: dict[uuid.UUID, int] = {}
    for signal in signals:
        if signal.case_id is None:
            continue
        causes.setdefault(signal.case_id, set()).add(coverage_causes.coverage_cause(signal))
        held[signal.case_id] = held.get(signal.case_id, 0) + 1
    roll_ups: dict[tuple[uuid.UUID, tuple[str, str]], CtemCase] = {}
    pending: dict[tuple[uuid.UUID, tuple[str, str]], list[CtemCase]] = {}
    for case in rows:
        keyed = coverage_case.cause_of_key(case.keys or [])
        if keyed is not None:
            roll_ups.setdefault((case.organization_id, keyed), case)
            continue
        found = causes.get(case.id) or set()
        cause = next(iter(found)) if len(found) == 1 else None
        if cause is None:
            continue
        pending.setdefault((case.organization_id, cause), []).append(case)
    merged = 0
    budget = COVERAGE_MERGE_BATCH
    for (organization_id, cause), cases in pending.items():
        if budget <= 0:
            break
        if past_deadline(deadline):
            text_cut.mark_cut(run)
            break
        key = coverage_causes.coverage_cause_key(*cause)
        cases.sort(
            key=lambda c: (
                -held.get(c.id, 0),
                clock.as_utc(c.created_at) or datetime.max.replace(tzinfo=UTC),
                str(c.id),
            )
        )
        survivor = roll_ups.get((organization_id, cause))
        rolled_up = survivor is None
        others = cases if survivor is not None else cases[1:]
        survivor = survivor or cases[0]
        others = others[:budget]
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
                        reason=COVERAGE_MERGE_REASON,
                        now=now,
                    )
                elif not await case_locks.held_for_rekey(db, survivor):
                    continue
                # The per-device keys leave the roll-up: a device's own later gap joins by the cause key.
                keys = [
                    k
                    for k in survivor.keys or []
                    if not str(k).startswith(
                        (coverage_causes.PER_ASSET_COVERAGE_PREFIX, coverage_causes.COVERAGE_CAUSE_PREFIX)
                    )
                ]
                survivor.keys = [key, *keys]
                await coverage_titles.retitle_coverage_cause(db, survivor, now=now, rolled_up=rolled_up)
        except Exception:
            logger.warning("CTEM coverage cases of %s not rolled up; the next sweep retries", cause, exc_info=True)
            continue
        roll_ups[(organization_id, cause)] = survivor
        merged += len(others)
        budget -= len(others)
        if events is not None:
            events.verticals.add(vertical)
            events.frame(survivor, "merge", now)
    return merged
