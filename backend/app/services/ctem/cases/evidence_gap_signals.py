# SPDX-License-Identifier: Apache-2.0

"""One signal per evidence gap (#7326): its key, the end of the gap, and the fold of the earlier copies.

A gap is an asset and a state (or a tenant and a connector sync that emptied). Its signal is keyed
``<path>:<source>:asset:<asset id>:<state>:open``: a later evidence date updates it. Once the source reads
that the gap ended, the key ends with ``closed:<time>`` instead, so the same gap raises a new signal when it
comes back. Before, the key ended with the date of the last evidence, and one gap was recorded again each
time that date moved.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

#: The two paths of the evidence gaps.
GAP_PATHS: tuple[str, ...] = ("control_decay", "blind_spot")
_OPEN, _CLOSED = "open", "closed"
#: Why the member of an earlier copy closes: the gap keeps one signal, whose member stays open.
FOLDED = "the same gap, now kept as one signal"
#: The states of an earlier copy the fold may delete; one a person dismissed is kept as it is.
_FOLDABLE: frozenset[str] = frozenset({"new", "confirmed", "to_validate", "watchlist", "discarded"})


def asset_gap_key(path: str, provider: str, asset_id: str, state: str) -> str:
    """The key of the signal of one asset in one state, while the gap lasts (pure)."""
    return f"{path}:{provider}:asset:{asset_id}:{state}:{_OPEN}"


def source_gap_key(provider: str, tenant: str, kind: str) -> str:
    """The key of the signal of one connector sync that emptied in one tenant, while it reads so (pure)."""
    return f"blind_spot:{provider}:source:{tenant}:{kind}:{_OPEN}"


def _ended(key: str, mark: str) -> str:
    """The key of a gap that ended, freed for the next time it opens."""
    suffix = f":{_CLOSED}:{mark}"
    return f"{key.removesuffix(f':{_OPEN}')[: 200 - len(suffix)]}{suffix}"


def _asset_and_state(key: str) -> tuple[str, str, str] | None:
    """``(asset id, state, what ends the key)`` of an asset gap's key, ``None`` for any other key (pure)."""
    parts = key.split(":", 5)
    return (parts[3], parts[4], parts[5]) if len(parts) == 6 and parts[2] == "asset" else None


async def _signals(db: AsyncSession, organization_id: uuid.UUID, provider: str, kind: str) -> Sequence[CtemSignal]:
    """The gap signals of *provider* the pass recorded, of one *kind* (``asset`` or ``source``)."""
    prefixes = or_(*(CtemSignal.dedupe_key.like(f"{path}:{provider}:{kind}:%") for path in GAP_PATHS))
    rows = await db.execute(
        select(CtemSignal).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.recorded_by == SYSTEM_ACTOR,
            CtemSignal.trigger_path.in_(GAP_PATHS),
            prefixes,
            CtemSignal.dedupe_key.not_like(f"%:{_CLOSED}:%"),
            CtemSignal.dedupe_key.not_like("%:rescoped:%"),
        )
    )
    return rows.scalars().all()


async def end_gaps(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    tenant: str,
    states: Mapping[str, Collection[str]],
    syncs: Mapping[str, bool],
    now: datetime,
) -> int:
    """Free the key of each gap a whole pass read as ended; how many.

    *states*: the states each asset was read in; a gap of another state of that asset ended. *syncs*: per
    connector sync of *tenant*, whether it reads emptied. An asset or a sync the pass did not read keeps
    its key: absence proves nothing. So does a gap an open case still holds: were it to come back, that case
    has it already. The signal and its case stay as they are. The caller commits.
    """
    over: list[CtemSignal] = []
    if states:
        for signal in await _signals(db, organization_id, provider, "asset"):
            read = _asset_and_state(signal.dedupe_key)
            if read is not None and read[2] == _OPEN and read[0] in states and read[1] not in states[read[0]]:
                over.append(signal)
    refilled = {source_gap_key(provider, tenant, kind) for kind, emptied in syncs.items() if not emptied}
    if refilled:
        over += [s for s in await _signals(db, organization_id, provider, "source") if s.dedupe_key in refilled]
    members = await _held_open(db, over)
    ended = [signal for signal in over if str(signal.id) not in members]
    for signal in ended:
        signal.dedupe_key = _ended(signal.dedupe_key, now.isoformat())
    if ended:
        await db.flush()
    return len(ended)


def _when(value: object) -> datetime | None:
    try:
        return clock.as_utc(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


async def free_resolved(
    db: AsyncSession, *, organization_id: uuid.UUID, evidence_dates: Mapping[str, str], now: datetime
) -> int:
    """Free the key of a gap that came back since its case was resolved, no pass having read it closed; how many.

    *evidence_dates*: the last evidence date read now, per key. Evidence newer than the resolution still shows
    the gap, or, for an expired one, evidence newer than the signal's came and aged past the delay between two
    passes. Either raises a new signal. The caller commits.
    """
    dated = {key: at for key, date in evidence_dates.items() if (at := _when(date)) is not None}
    if not dated:
        return 0
    rows = await db.execute(
        select(CtemSignal, CtemCase.state_since)
        .join(CtemCase, CtemCase.id == CtemSignal.case_id)
        .where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.recorded_by == SYSTEM_ACTOR,
            CtemSignal.dedupe_key.in_(sorted(dated)),
            CtemCase.state == "resolved",
        )
    )
    freed = 0
    for signal, resolved_at in rows.all():
        read = _asset_and_state(signal.dedupe_key)
        aged = read is not None and read[1] == "expired"
        since = _when((signal.evidence or {}).get("last_evidence_at")) if aged else clock.as_utc(resolved_at)
        if since is not None and dated[signal.dedupe_key] > since:
            signal.dedupe_key = _ended(signal.dedupe_key, now.isoformat())
            freed += 1
    if freed:
        await db.flush()
    return freed


async def _held_open(db: AsyncSession, signals: Sequence[CtemSignal]) -> dict[str, CtemCaseIssue]:
    """The open member of each of *signals*, in a case still open or whose risk is accepted, by signal id."""
    case_ids = {s.case_id for s in signals if s.case_id is not None}
    if not case_ids:
        return {}
    rows = await db.execute(
        select(CtemCaseIssue)
        .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
        .where(
            CtemCaseIssue.case_id.in_(case_ids),
            CtemCaseIssue.source == SIGNAL_SOURCE,
            CtemCaseIssue.open.is_(True),
            CtemCase.state.in_((*OPEN_STATES, "accepted_risk")),
        )
    )
    return {str(issue.external_id): issue for issue in rows.scalars()}


def _deletable(signal: CtemSignal) -> bool:
    reason = signal.decision.get("reason_code") if isinstance(signal.decision, dict) else None
    return signal.case_id is None and signal.state in _FOLDABLE and reason != "dismissed_by_user"


async def fold_copies(
    db: AsyncSession, *, organization_id: uuid.UUID, provider: str, sole_tenant: str, now: datetime
) -> int:
    """Bring the signals keyed on an evidence date to one signal per gap; how many copies folded.

    The kept signal is the newest one with an open member in a case, else the newest. A copy that no case holds
    is merged into it. One a case holds stays with its case: its member closes when the kept signal's member is
    open in the same case, so no case closes and none loses its last member here. The keys of the emptied syncs
    named no tenant: they are brought over only when the account has one (*sole_tenant*). Idempotent: once
    folded, no key ends with a date. The caller commits.
    """
    groups: dict[str, list[CtemSignal]] = {}
    for signal in await _signals(db, organization_id, provider, "asset"):
        read = _asset_and_state(signal.dedupe_key)
        if read is not None:
            groups.setdefault(asset_gap_key(signal.trigger_path, provider, read[0], read[1]), []).append(signal)
    if sole_tenant:
        for signal in await _signals(db, organization_id, provider, "source"):
            rest = signal.dedupe_key.split(":", 3)[3]
            key = signal.dedupe_key if rest.endswith(f":{_OPEN}") else ""
            groups.setdefault(key or source_gap_key(provider, sole_tenant, rest.split(":", 1)[0]), []).append(signal)
    groups = {key: rows for key, rows in groups.items() if any(s.dedupe_key != key for s in rows)}
    members = await _held_open(db, [s for rows in groups.values() for s in rows])
    folded = 0
    gone: list[uuid.UUID] = []
    for key, rows in groups.items():
        rows.sort(key=lambda s: (str(s.id) in members, s.last_seen_at, str(s.id)), reverse=True)
        kept, copies = rows[0], rows[1:]
        newest = max(rows, key=lambda s: s.last_seen_at)
        evidence, label = dict(newest.evidence or {}), newest.subject_label
        for copy in copies:
            folded += 1
            if _deletable(copy):
                kept.seen_count = int(kept.seen_count or 1) + int(copy.seen_count or 1)
                kept.first_seen_at = min(kept.first_seen_at, copy.first_seen_at)
                gone.append(copy.id)
                continue
            member = members.get(str(copy.id))
            if member is not None and str(kept.id) in members and copy.case_id == kept.case_id:
                member.open = False
                db.add(
                    case_events.case_event(
                        member.case_id,
                        SYSTEM_ACTOR,
                        "issue_closed",
                        now,
                        issue=f"{SIGNAL_SOURCE}:{copy.id}",
                        reason=FOLDED,
                    )
                )
            copy.dedupe_key = _ended(copy.dedupe_key, str(copy.id))
        kept.evidence = ctem_signals.merge_evidence(kept.evidence, evidence)
        kept.subject_label, kept.last_seen_at = label, newest.last_seen_at
        kept.updated_at = now
        # The copies leave the key first: it is unique.
        await db.flush()
        if gone:
            await db.execute(
                delete(CtemSignal).where(CtemSignal.id.in_(gone)).execution_options(synchronize_session=False)
            )
            gone = []
        kept.dedupe_key = key
        await db.flush()
    return folded
