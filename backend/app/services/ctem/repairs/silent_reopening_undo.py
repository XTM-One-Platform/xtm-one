# SPDX-License-Identifier: Apache-2.0

"""Close again the issues a build before #7453 reopened on a silence that came after the fix was proven.

Such a build judged an issue its source had already closed on what its device sends today. The right reopenings of
#6632 (a finding closed on silence) carry the same line, so an issue closes again only when a source close had closed
it before and one of these is dated after the finding was last listed (:func:`_proof`):

- a conclusive pass that covers the device, never the source re-scan a close writes itself;
- the sensor data its inventory record holds (``sensor_active_at``) from before the reopening. The record's last
  contact is a check-in: it never proves a fix. A date the record took while a finding of the device was held is not
  taken either, since an active status proves nothing then (#7319).

The issue stays open with no such date, on a device silent since the last listing (the next read would hold the
finding again), after a newer failed check, while its source still lists the finding, or when a person reopened the
case after that close. When the last issue closes and no person acted since the reopening, the case closes as any
source close, its open cards with it and no notification. An issue closed here is a candidate no more.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.user import User
from app.services.ctem.assets import case_check_evidence
from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
from app.services.ctem.cases import case_asset_table, case_issue_fold, member_close, pass_coverage, source_reopen
from app.services.ctem.core import folded_text
from app.services.ctem.core.check_results import RESCAN_KIND
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import accepted_risk_fixed, accepted_risks, case_events, close_reasons
from app.services.ctem.scoping import advisory_members, case_history, commit_events
from app.services.exposure_findings import provider_keys
from app.services.sensor_activity import stamp

logger = logging.getLogger(__name__)

#: The cases read at a time.
BATCH = 200


async def candidates(db: AsyncSession, after: uuid.UUID | None = None) -> list[uuid.UUID]:
    """The next cases, by id, with an open issue a reopening on silence is written for."""
    event, member = CtemCaseEvent, CtemCaseIssue
    written = (
        select(event.id)
        .join(member, member.case_id == event.case_id)
        .where(
            event.case_id == CtemCase.id,
            event.kind == "issue_reopened",
            event.actor == SYSTEM_ACTOR,
            event.reason.like(source_reopen.UNPROVEN_LIKE),
            member.open.is_(True),
            member.source == close_reasons.SIGNAL_SOURCE,
            event.issue == func.concat(member.source, ":", member.external_id),
        )
    )
    query = select(CtemCase.id).where(CtemCase.demo.is_(False), written.exists()).order_by(CtemCase.id).limit(BATCH)
    if after is not None:
        query = query.where(CtemCase.id > after)
    return list((await db.execute(query)).scalars())


@dataclass
class _Read:
    """What one case holds, read once."""

    case: CtemCase
    history: Sequence[CtemCaseEvent]
    people: Collection[str]
    #: ``None``: the devices of the case could not be read.
    devices: Sequence[case_asset_table.CaseDevice] | None = None
    named: dict[int, tuple[set[str], bool]] = field(default_factory=dict)

    async def covers(self, db: AsyncSession, entry: Mapping[str, Any], about: Collection[str]) -> bool:
        """Whether the check *entry* speaks for the devices *about* (``pass_coverage``)."""
        if id(entry) not in self.named:
            names = await case_asset_table.named_by(db, self.case.organization_id, self.devices or (), entry)
            self.named[id(entry)] = (names, pass_coverage.names_a_device(entry))
        names, sure = self.named[id(entry)]
        if names or sure:
            return bool(about) and set(about) <= names
        return not entry.get(pass_coverage.LEFT_OPEN)


async def _people(db: AsyncSession, history: Sequence[CtemCaseEvent]) -> set[str]:
    ids = {found for e in history if (found := accepted_risks.person_id(e.actor)) is not None}
    if not ids:
        return set()
    return {str(i) for i in (await db.execute(select(User.id).where(User.id.in_(ids)))).scalars()}


def _reopens(event: CtemCaseEvent) -> bool:
    """Whether *event* opened a closed case again (pure)."""
    return event.kind == "state" and event.from_value in CLOSED_STATES and event.to_value in OPEN_STATES


def _undoable(read: _Read, ref: str) -> datetime | None:
    """When the issue *ref* was reopened on silence after a source close no person overruled (pure), else ``None``."""
    said = [e for e in read.history if e.issue == ref and e.kind in ("issue_closed", "issue_reopened")]
    if len(said) < 2:
        return None
    close, last = said[-2:]
    if last.kind != "issue_reopened" or last.actor != SYSTEM_ACTOR or not source_reopen.reopened_unproven(last.reason):
        return None
    if not close_reasons.is_source_close(close.kind, close.actor, close.reason):
        return None
    overruled = any(_reopens(e) and e.actor in read.people and e.at >= close.at for e in read.history)
    return None if overruled else last.at


async def _checked(db: AsyncSession, read: _Read, about: Collection[str], listed: str) -> str | None:
    """The date of the newest pass after *listed* that proves the devices *about* fixed; ``""``: a check denies it."""
    found: str | None = None
    for entry in read.case.validations or []:
        if not isinstance(entry, Mapping):
            continue
        at = case_check_evidence.own_date(entry)
        if not case_check_evidence.is_before(listed, at):
            continue
        if case_check_evidence.proves_exposure(entry):
            # A device nobody can tell may be the one the check found exposed.
            if not about or await read.covers(db, entry, about):
                return ""
        elif pass_coverage.proves(entry) and entry.get("kind") != RESCAN_KIND and about:
            since = (e for e in read.history if _reopens(e) and not source_reopen.reopened_unproven(e.reason))
            if not any(case_check_evidence.is_before(at, e.at.isoformat()) for e in since) and await read.covers(
                db, entry, about
            ):
                found = str(at)
    return found


async def _device_dates(db: AsyncSession, signal: CtemSignal) -> tuple[datetime | None, datetime | None]:
    """``(last contact, last sensor data)`` of the signal's device, as its one inventory record holds them."""
    record = OrganizationAssetRecord
    said = await db.execute(
        select(record.last_seen_at, record.fields["sensor_active_at"].astext).where(
            record.organization_id == signal.organization_id,
            func.lower(record.source) == str(signal.source_provider).lower(),
            func.lower(record.external_id) == _device(signal).lower(),
        )
    )
    rows = said.all()
    return (stamp(rows[0][0]), stamp(rows[0][1])) if len(rows) == 1 else (None, None)


def _device(signal: CtemSignal) -> str:
    return str(signal.source_external_id).split(":", 1)[0]


async def _held_by(db: AsyncSession, signal: CtemSignal, at: datetime) -> bool:
    """Whether a finding of the signal's device was held already at *at*: an active status proves nothing then."""
    finding = ExposureFinding
    query = select(finding.id).where(
        finding.organization_id == signal.organization_id,
        finding.source_provider.in_(provider_keys([str(signal.source_provider)])),
        finding.asset_key == _device(signal),
        finding.held_at <= at,
    )
    return (await db.execute(query.limit(1))).first() is not None


async def _proof(db: AsyncSession, read: _Read, signal: CtemSignal, reopened: datetime) -> str | None:
    """What proves the finding of *signal* gone since it was last listed, as the history says it, else ``None``."""
    alike = await db.execute(
        select(CtemSignal.last_seen_at, CtemSignal.case_id, CtemSignal.decision[CLOSED_AT_SOURCE].astext).where(
            CtemSignal.organization_id == signal.organization_id,
            CtemSignal.source_provider == signal.source_provider,
            CtemSignal.source_external_id == signal.source_external_id,
        )
    )
    rows = alike.all()
    # One the source has not closed on another case would have the next read reopen this one with it.
    if any(case_id not in (None, read.case.id) and not mark for _at, case_id, mark in rows):
        return None
    if "open" in (await accepted_risk_fixed.source_states(db, [signal], read.case)).values():
        return None
    listed = max(at for at, _case, _mark in rows)
    contact, sent = await _device_dates(db, signal)
    if any(at is not None and at <= listed for at in (contact, sent)):
        return None  # #6632: silent since it was last listed, so the next read would hold it again
    names = await case_asset_table.names_of_signals(db, read.case, {str(signal.id)})
    folded = {folded_text.fold(n) for n in names or ()}
    about = {d.name for d in read.devices or () if folded & d.names}
    checked = await _checked(db, read, about, listed.isoformat())
    if checked:
        return f"a check passed on {checked[:16].replace('T', ' ')} UTC, after it was last listed"
    if checked is None and sent is not None and sent <= reopened and not await _held_by(db, signal, sent):
        return f"its device sent data until {sent:%Y-%m-%d %H:%M} UTC, after it was last listed"
    return None


async def undo(db: AsyncSession, case: CtemCase, *, now: datetime | None = None) -> int:
    """Close again the issues of *case*, locked, a wrong reopening left open; how many. The caller commits."""
    now = now or datetime.now(UTC)
    history = (await case_history.events_of(db, [case.id])).get(case.id, [])
    read = _Read(case, history, await _people(db, history))
    wrong: dict[str, datetime] = {}
    for ref in sorted({str(e.issue) for e in history if source_reopen.reopened_unproven(e.reason) and e.issue}):
        if (at := _undoable(read, ref)) is not None:
            wrong[ref] = at
    if not wrong:
        return 0
    read.devices = await case_asset_table.device_rows(db, case)
    if read.devices is None:
        return 0
    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars().all()
    behind: dict[str, tuple[CtemCaseIssue, list[tuple[CtemSignal, str]]]] = {}
    for signal in signals:
        said = signal.decision if isinstance(signal.decision, dict) else {}
        if CLOSED_AT_SOURCE not in said or said[CLOSED_AT_SOURCE]:
            continue  # the reopening left a null where the mark of the close was
        member = await advisory_members.member_of(db, signal)
        ref = f"{member.source}:{member.external_id}" if member is not None else ""
        if member is None or not member.open or ref not in wrong:
            continue
        if why := await _proof(db, read, signal, wrong[ref]):
            behind.setdefault(ref, (member, []))[1].append((signal, why))
    closed: list[tuple[str, CtemSignal, str]] = []
    for ref, (member, proven) in behind.items():
        for signal, _why in proven:
            case_issue_fold.mark_source_state(signal, closed_at=now)
        await db.flush()
        if await case_issue_fold.open_at_source(db, member):
            continue
        signal, why = proven[-1]
        member.open = False
        reason = f"{close_reasons.SOURCE_CLOSE}: {signal.source_provider} {signal.source_external_id}"[:180]
        reason = f"{reason}; {why}"[:300]
        db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "issue_closed", now, issue=ref, reason=reason))
        closed.append((ref, signal, reason))
    await db.flush()
    if closed:
        since = min(wrong[ref] for ref, _signal, _reason in closed)
        if not any(e.at >= since and e.actor in read.people for e in history):
            last = next((e for e in reversed(history) if _reopens(e)), None)
            _ref, signal, reason = closed[-1]
            await member_close.settle_case(
                db,
                case,
                provider=str(signal.source_provider),
                external_id=str(signal.source_external_id),
                note=reason,
                now=now,
                decisions=last is None or not source_reopen.reopened_unproven(last.reason),
            )
    return len(closed)


async def run_repair() -> dict[str, int]:
    """Correct every case, one transaction each; a case another writer holds is read again at the next start."""
    from app.core.database import async_session

    out = {"read": 0, "closed": 0, "failed": 0}
    after: uuid.UUID | None = None
    while True:
        async with async_session() as db:
            ids = await candidates(db, after)
        for case_id in ids:
            out["read"] += 1
            try:
                async with async_session() as db:
                    locked = select(CtemCase).where(CtemCase.id == case_id).with_for_update(skip_locked=True)
                    case = (await db.execute(locked)).scalar_one_or_none()
                    if case is None:
                        continue
                    if closed := await undo(db, case):
                        # The cached lists are dropped, nothing is announced.
                        commit_events.on_commit(db).verticals.add(case.vertical)
                        out["closed"] += closed
                    await db.commit()
            except Exception:  # one case never stops the others
                logger.warning("CTEM #7453: the issues of case %s are not corrected", case_id, exc_info=True)
                out["failed"] += 1
        if len(ids) < BATCH:
            break
        after = ids[-1]
    if out["closed"] or out["failed"]:
        logger.info("CTEM #7453: issues reopened on a silence after their fix: %s", out)
    return out


__all__ = ["candidates", "run_repair", "undo"]
