# SPDX-License-Identifier: Apache-2.0

"""Re-scope the open CTEM cases against the current profile and inventory (#4181).

A case opened on a subject that later stops being true stays open: the gate never moves a
``case_opened`` signal, and the passes only open. :func:`rescope` decides again every member
signal of the matched open cases and closes as ``not_relevant`` the cases whose every member
no longer holds, through the close path of the #3950 rollback (pending gates and timers
cancelled, decision groups pruned, open evidence requests answered, ``ctem_case.resolved``
raised with the kind).

The rule decided today is the ``stale_asset`` one, from both of its sources:

- the inventory pass (``stale_asset:xtm_one:<detail>:<record id>``): an ``unseen`` record whose
  ``last_seen_at`` is now within ``attack_surface.stale_after_days`` no longer holds (seen
  again, or under a raised threshold); an ``orphaned`` record whose sync exists again no
  longer holds;
- the attack-surface pass (``stale_asset:attack_surface:<host>:unseen``): a host whose baseline
  ``last_seen_at`` is within the threshold no longer holds.

A record or host the platform cannot read any more holds (never a close on missing evidence),
and so does a member of another source or path. A case with a validation plan is never closed
by it (#857: it closes on its passing validation). A closed case's signals carry the decision and
are re-keyed, and the attack-surface baseline forgets their key, so a record or host that crosses
the threshold again raises a fresh signal and opens a fresh case. The kept ``unseen`` signals
of the inventory have their label rewritten with the current threshold.

``dry_run`` (the default) writes nothing. The caller commits, then publishes ``pending``.
"""

from __future__ import annotations

import re
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

#: The trigger paths a rule decides again today.
RESCOPED_PATHS: tuple[str, ...] = ("stale_asset",)
#: Open cases one call reads at most, oldest id first; ``next_cursor`` continues.
PAGE = 200
#: The seconds one call spends before it answers what it counted and the next cursor.
DEADLINE_SECONDS = 60.0
#: Case ids one answer lists per list, the rest counted.
ID_CAP = 200
#: The reason code written on the signals of a case it closed.
REASON_CODE = "rescoped_no_longer_holds"
EVIDENCE_LEAD = "re-scope (#4181)"
#: What a member's verdict says when it no longer holds.
SEEN_AGAIN = "seen_again"
UNDER_THRESHOLD = "under_threshold"
SYNC_RESTORED = "sync_restored"
#: Why a case stays open.
OTHER_MEMBER_HOLDS = "other_member_holds"
STILL_STALE = "still_stale"
VALIDATION_PLAN = "validation_plan"
NOT_READABLE = "not_readable"
NO_RULE = "no_rescope_rule"

_INVENTORY = "stale_asset:xtm_one:"
_SURFACE = "stale_asset:attack_surface:"


@dataclass(frozen=True)
class Verdict:
    """One member signal decided again: ``holds``, the reason code and the evidence line."""

    holds: bool
    reason: str
    evidence: str = ""


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _recorded_seen(signal: Any) -> datetime | None:
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    try:
        return _utc(datetime.fromisoformat(str(evidence.get("last_seen_at"))))
    except (TypeError, ValueError):
        return None


def _seen_reason(signal: Any, seen: datetime) -> str:
    """``seen_again`` when the subject was seen after the sighting the signal recorded, else ``under_threshold``."""
    before = _recorded_seen(signal)
    return SEEN_AGAIN if before is None or seen > before else UNDER_THRESHOLD


def decide_member(
    signal: Any,
    *,
    records: dict[str, Any],
    sync_ids: set[str],
    hosts: dict[str, Any],
    now: datetime,
    stale_days: int,
    record_sources: tuple[str, ...] = (),
) -> Verdict:
    """Whether *signal* still holds today (pure): see the module rule.

    *record_sources* narrows the rule to inventory records of those sources (#4210): any other
    member holds (``no_rescope_rule``), so the case stays open.
    """
    key = str(signal.dedupe_key or "")
    if signal.trigger_path not in RESCOPED_PATHS:
        return Verdict(True, NO_RULE)
    if record_sources and not key.startswith(_INVENTORY):
        return Verdict(True, NO_RULE)
    limit = now - timedelta(days=stale_days)
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    if key.startswith(_INVENTORY):
        record = records.get(str(evidence.get("record_id") or ""))
        if record is None:
            return Verdict(True, NOT_READABLE)
        if record_sources and str(record.source or "") not in record_sources:
            return Verdict(True, NO_RULE)
        where = f"record {record.name} (source {record.source})"
        if str(evidence.get("detail") or "") == "orphaned":
            sync_id = str(record.sync_id or "")
            if sync_id and sync_id not in sync_ids:
                return Verdict(True, STILL_STALE)
            return Verdict(False, SYNC_RESTORED, f"{where}: its sync exists again")
        seen = _utc(record.last_seen_at)
        if seen is None or seen < limit:
            return Verdict(True, STILL_STALE)
        return Verdict(
            False,
            _seen_reason(signal, seen),
            f"{where} last seen {seen.isoformat()}, within the {stale_days}-day threshold",
        )
    if key.startswith(_SURFACE) and key.endswith(":unseen"):
        host = key[len(_SURFACE) : -len(":unseen")]
        row = hosts.get(host)
        seen = _utc(getattr(row, "last_seen_at", None)) if row is not None else None
        if seen is None:
            return Verdict(True, NOT_READABLE)
        if seen < limit:
            return Verdict(True, STILL_STALE)
        return Verdict(
            False,
            _seen_reason(signal, seen),
            f"host {host} last seen {seen.isoformat()} by the attack-surface pass, within the {stale_days}-day threshold",
        )
    return Verdict(True, NO_RULE)


def case_outcome(validation_plan: bool, signal_verdicts: list[Verdict], other_members: int) -> tuple[bool, str]:
    """``(closes, reason)`` of one case from its open members (pure).

    It closes only when it has at least one signal member, every one no longer holds, no member
    of another source is open and it carries no validation plan; the reason is the most frequent
    member reason of that side.
    """
    if validation_plan:
        return False, VALIDATION_PLAN
    if not signal_verdicts:
        return False, NO_RULE
    holding = [v.reason for v in signal_verdicts if v.holds]
    if holding:
        if len(holding) < len(signal_verdicts):
            return False, OTHER_MEMBER_HOLDS
        return False, Counter(holding).most_common(1)[0][0]
    if other_members:
        return False, OTHER_MEMBER_HOLDS
    return True, Counter(v.reason for v in signal_verdicts).most_common(1)[0][0]


def _cursor(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise ValueError("cursor must be the next_cursor a previous call answered") from None


async def _case_page(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    paths: list[str],
    states: list[str],
    case_ids: list[uuid.UUID],
    after: uuid.UUID | None,
    size: int,
) -> tuple[int, list[CtemCase]]:
    where = [
        CtemCase.organization_id == organization_id,
        CtemCase.state.in_(states),
        CtemCase.demo.is_(False),
        CtemCase.trigger_path.in_(paths),
    ]
    if case_ids:
        where.append(CtemCase.id.in_(case_ids))
    total = int((await db.execute(select(func.count()).select_from(CtemCase).where(*where))).scalar_one() or 0)
    statement = select(CtemCase).where(*where)
    if after is not None:
        statement = statement.where(CtemCase.id > after)
    return total, list((await db.execute(statement.order_by(CtemCase.id).limit(size))).scalars())


async def _open_members(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CtemCaseIssue]]:
    out: dict[uuid.UUID, list[CtemCaseIssue]] = defaultdict(list)
    if case_ids:
        rows = await db.execute(
            select(CtemCaseIssue).where(CtemCaseIssue.case_id.in_(case_ids), CtemCaseIssue.open.is_(True))
        )
        for row in rows.scalars():
            out[row.case_id].append(row)
    return out


async def _signals(db: AsyncSession, ids: list[uuid.UUID]) -> dict[str, CtemSignal]:
    if not ids:
        return {}
    rows = await db.execute(select(CtemSignal).where(CtemSignal.id.in_(ids)))
    return {str(r.id): r for r in rows.scalars()}


async def _records(db: AsyncSession, organization_id: uuid.UUID, signals: list[CtemSignal]) -> dict[str, Any]:
    from app.models.organization_asset_record import OrganizationAssetRecord

    ids: list[uuid.UUID] = []
    for s in signals:
        evidence = s.evidence if isinstance(s.evidence, dict) else {}
        try:
            ids.append(uuid.UUID(str(evidence.get("record_id"))))
        except ValueError:
            continue
    if not ids:
        return {}
    rows = await db.execute(
        select(OrganizationAssetRecord).where(
            OrganizationAssetRecord.organization_id == organization_id, OrganizationAssetRecord.id.in_(ids)
        )
    )
    return {str(r.id): r for r in rows.scalars()}


async def _hosts(db: AsyncSession, organization_id: uuid.UUID, signals: list[CtemSignal]) -> dict[str, Any]:
    from app.models.ctem_surface_observation import CtemSurfaceObservation

    names = [
        s.dedupe_key[len(_SURFACE) : -len(":unseen")]
        for s in signals
        if s.dedupe_key.startswith(_SURFACE) and s.dedupe_key.endswith(":unseen")
    ]
    if not names:
        return {}
    rows = await db.execute(
        select(CtemSurfaceObservation).where(
            CtemSurfaceObservation.organization_id == organization_id, CtemSurfaceObservation.host.in_(names)
        )
    )
    return {r.host: r for r in rows.scalars()}


async def _sync_ids(db: AsyncSession) -> set[str]:
    from app.models.organization_context import OrganizationContextSync

    return {str(i) for i in (await db.execute(select(OrganizationContextSync.id))).scalars()}


def _rekeyed(key: str, at: datetime) -> str:
    """A closed signal's key, freed for the next sighting of the same record or host."""
    suffix = f":rescoped:{int(at.timestamp())}"
    return f"{key[: 200 - len(suffix)]}{suffix}"


def _refreshed_label(signal: CtemSignal, record: Any, now: datetime, stale_days: int) -> str | None:
    """The label of a kept inventory ``unseen`` signal as the pass writes it today, or ``None`` when unchanged.

    Since #4210 the label carries no day count and no threshold (they are in the evidence).
    """
    from app.services.ctem_inventory_staleness import _reason

    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    if record is None or evidence.get("detail") != "unseen" or not str(signal.dedupe_key).startswith(_INVENTORY):
        return None
    seen = _utc(record.last_seen_at)
    if seen is None:
        return None
    days = max(stale_days, (now - seen).days)
    label = f"{record.name}: {_reason('unseen', {'days_unseen': days}, stale_days)}"[:300]
    return None if label == signal.subject_label else label


#: The day count and threshold an inventory case title carried before #4210.
_TITLE_COUNT = re.compile(r": not seen by its source for \d+ days \(threshold \d+\)")


def refreshed_title(title: str) -> str | None:
    """A ``stale_asset`` case title without the day count and threshold it was opened with (#4210, pure).

    ``None`` when the title carries none.
    """
    new = _TITLE_COUNT.sub(": not seen by its source", title or "")
    return None if new == title else new


async def rescope(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    trigger_paths: list[str] | None = None,
    states: list[str] | None = None,
    case_ids: list[uuid.UUID] | None = None,
    dry_run: bool = True,
    cursor: str | None = None,
    limit: int | None = None,
    seconds: float | None = None,
    reason: str | None = None,
    actor: str | None = None,
    clock: Any = time.monotonic,
    now: datetime | None = None,
    record_sources: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Re-scope the matched open cases; see the module rule. ``ValueError`` on a bad filter or cursor.

    *record_sources* (#4210): only inventory records of those sources may close a case.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services import organization_context as org_context
    from app.services.ctem_case_delete import cancel_case_work
    from app.services.ctem_cases_store import answer_open_evidence_requests
    from app.services.ctem_inventory_staleness import DEFAULT_STALE_DAYS

    paths = list(dict.fromkeys(trigger_paths or RESCOPED_PATHS))
    unknown = [p for p in paths if p not in RESCOPED_PATHS]
    if unknown:
        raise ValueError(f"trigger_path {unknown[0]!r} has no re-scope rule yet: one of {', '.join(RESCOPED_PATHS)}")
    wanted = list(dict.fromkeys(states or OPEN_STATES))
    closed_states = [s for s in wanted if s not in OPEN_STATES]
    if closed_states:
        raise ValueError(f"state {closed_states[0]!r} is not an open state: one of {', '.join(OPEN_STATES)}")
    after = _cursor(cursor)
    size = max(1, min(int(limit or PAGE), PAGE))
    at = now or datetime.now(UTC)
    deadline = clock() + (DEADLINE_SECONDS if seconds is None else max(0.0, float(seconds)))
    version, profile = await org_context.current_profile(db, organization_id)
    surface = getattr(profile, "attack_surface", None)
    stale_days = int(getattr(surface, "stale_after_days", DEFAULT_STALE_DAYS) or DEFAULT_STALE_DAYS)
    total, cases = await _case_page(
        db,
        organization_id=organization_id,
        paths=paths,
        states=wanted,
        case_ids=list(case_ids or []),
        after=after,
        size=size + 1,
    )
    more = len(cases) > size
    cases = cases[:size]
    members = await _open_members(db, [c.id for c in cases])
    signal_ids: list[uuid.UUID] = []
    for rows in members.values():
        for m in rows:
            if m.source == loop.SIGNAL_SOURCE:
                try:
                    signal_ids.append(uuid.UUID(m.external_id))
                except ValueError:
                    continue
    signals = await _signals(db, signal_ids)
    every = list(signals.values())
    records = await _records(db, organization_id, every)
    hosts = await _hosts(db, organization_id, every)
    sync_ids = await _sync_ids(db)
    pending = loop.PendingEvents()
    closing: list[str] = []
    kept: list[str] = []
    by_reason: Counter[str] = Counter()
    kept_by_reason: Counter[str] = Counter()
    by_path: Counter[str] = Counter()
    gates_cancelled = labels_refreshed = read = 0
    version_no = getattr(version, "version", None)
    lead = f"{EVIDENCE_LEAD}: {(reason or '').strip()}".rstrip(": ")[:200]
    for index, case in enumerate(cases):
        if index and clock() >= deadline:
            break
        read += 1
        rows = members.get(case.id, [])
        mine = [signals[m.external_id] for m in rows if m.source == loop.SIGNAL_SOURCE and m.external_id in signals]
        others = len(rows) - len(mine)
        verdicts = [
            decide_member(
                s,
                records=records,
                sync_ids=sync_ids,
                hosts=hosts,
                now=at,
                stale_days=stale_days,
                record_sources=record_sources,
            )
            for s in mine
        ]
        closes, why = case_outcome(bool(getattr(case, "validation_plan", False)), verdicts, others)
        by_path[case.trigger_path] += 1
        if not closes:
            kept.append(str(case.id))
            kept_by_reason[why] += 1
            if not dry_run:
                for s in mine:
                    evidence = s.evidence if isinstance(s.evidence, dict) else {}
                    label = _refreshed_label(s, records.get(str(evidence.get("record_id") or "")), at, stale_days)
                    if label:
                        s.subject_label = label
                        s.updated_at = at
                        labels_refreshed += 1
                title = refreshed_title(case.title)
                if title:
                    case.title = title
                    labels_refreshed += 1
            continue
        by_reason[why] += 1
        closing.append(str(case.id))
        if dry_run:
            continue
        locked = await loop.locked_case(db, case.id)
        if locked is None or locked.state not in OPEN_STATES or locked.validation_plan:
            closing.pop()
            by_reason[why] -= 1
            continue
        lines = [v.evidence for v in verdicts if v.evidence]
        evidence_text = (
            f"{lead}; threshold {stale_days} days (profile version {version_no}); decided {at.isoformat()}: "
            + "; ".join(lines)
        )[:4000]
        member_reason = f"no longer holds: {why}"
        mine_ids = {str(s.id) for s in mine}
        for member in (m for m in rows if m.external_id in mine_ids):
            member.open = False
            db.add(
                loop._event(
                    locked.id,
                    actor or rules.SYSTEM_ACTOR,
                    "issue_closed",
                    at,
                    issue=f"{loop.SIGNAL_SOURCE}:{member.external_id}",
                    evidence=EVIDENCE_LEAD,
                    reason=member_reason,
                )
            )
        db.add(
            loop._transition(
                locked, "resolved", at, reason=member_reason, evidence=evidence_text, actor=actor or rules.SYSTEM_ACTOR
            )
        )
        locked.resolution_kind = rules.NOT_RELEVANT
        items, _ = await cancel_case_work(
            db,
            locked,
            item_result=f"Cancelled: CTEM case {locked.id} closed as not relevant ({why}, #4181).",
            timer_outcome=f"cancelled: CTEM case {locked.id} closed as not relevant ({REASON_CODE})",
            now=at,
            count_decision=True,
        )
        gates_cancelled += len(items)
        await answer_open_evidence_requests(db, locked, now=at)
        await _release(db, organization_id, mine, at=at, why=why)
        pending.add(
            loop.CASE_RESOLVED,
            loop.case_data(locked),
            loop._event_id(loop.CASE_RESOLVED, locked, f"rescope:{at.isoformat()}"),
        )
        pending.verticals.add(locked.vertical)
        pending.frame(locked, "state", at)
    if dry_run:
        await db.rollback()
    else:
        await db.flush()
    deferred = len(cases) - read
    next_cursor = str(cases[read - 1].id) if cases and (deferred or more) else None
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "stale_after_days": stale_days,
        "profile_version": version_no,
        "matched": total,
        "cases_read": read,
        "would_close" if dry_run else "closed": len(closing),
        "kept_open": len(kept),
        "by_reason": dict(by_reason),
        "kept_open_by_reason": dict(kept_by_reason),
        "by_path": dict(by_path),
        "case_ids_closing" if dry_run else "case_ids_closed": closing[:ID_CAP],
        "case_ids_kept_open": kept[:ID_CAP],
        "deferred": deferred,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }
    if not dry_run:
        out["gates_cancelled"] = gates_cancelled
        out["labels_refreshed"] = labels_refreshed
        out["pending"] = pending
    return out


async def _release(
    db: AsyncSession, organization_id: uuid.UUID, signals: list[CtemSignal], *, at: datetime, why: str
) -> None:
    """Re-key the signals of a closed case with their decision, and free their attack-surface key.

    The record or host that crosses the threshold again then records a new signal (a re-sighting of
    a ``case_opened`` one raises nothing), so a closed case does not silence the next staleness.
    """
    from app.models.ctem_surface_observation import CtemSurfaceObservation

    freed: dict[str, list[str]] = defaultdict(list)
    for s in signals:
        old = str(s.dedupe_key)
        if old.startswith(_SURFACE) and old.endswith(":unseen"):
            freed[old[len(_SURFACE) : -len(":unseen")]].append(old)
        s.dedupe_key = _rekeyed(old, at)
        # As the #3950 rollback: a signal bound to the case keeps case_opened (the resolved case owns it),
        # its decision says why; the re-key alone frees the next sighting.
        s.evidence = {**(s.evidence if isinstance(s.evidence, dict) else {}), "rescoped": REASON_CODE, "key": old}
        s.decision = {
            **(s.decision if isinstance(s.decision, dict) else {}),
            "outcome": "discarded",
            "reason": f"the case closed: the member no longer holds ({why})",
            "reason_code": REASON_CODE,
            "decided_at": at.isoformat(),
        }
        s.updated_at = at
    if freed:
        rows = await db.execute(
            select(CtemSurfaceObservation).where(
                CtemSurfaceObservation.organization_id == organization_id, CtemSurfaceObservation.host.in_(list(freed))
            )
        )
        for row in rows.scalars():
            gone = set(freed.get(row.host, []))
            row.signalled = [k for k in (row.signalled or []) if k not in gone]
