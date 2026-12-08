# SPDX-License-Identifier: Apache-2.0

"""Close the CTEM cases of an asset the inventory archived or removed (ctem-autoresolve-archived-asset).

A case opened from asset signals (control decay, blind spot, an exposure of a
host) stayed open, and its validation gate kept asking a person to test the
asset, after the asset left the inventory (an archived code repository, a
retired host, a deleted record). This pass, run by the scheduled case sweep
(:func:`app.services.ctem_case_loop.sweep`), closes them on a deterministic read
of the inventory, rules only:

- a signal member is retired only on a LIFECYCLE fact (#3802): every record of
  its asset carries a lifecycle marker (the ``archived``, ``retired`` or
  ``decommissioned`` tag: an archived GitHub or GitLab repository writes
  ``archived``), or no record holds the name any more and the change log shows a
  record of that name deleted. A source's activity status (``AssetEntry.status``
  ``inactive``, ``stale`` or ``agentless``: OpenAEV's ``asset_status``, "agent not
  seen") is never a retirement: for a blind spot or a control decay that
  inactivity is the finding itself;
- the asset is the canonical one: a record matched on the subject keeps the
  asset alive while any record of the same asset (``asset_id``) in another
  source has no lifecycle marker; a subject the inventory never held is never
  retired (an outside-lens hostname with no record stays open: doubt moves
  forward);
- a case is resolved only when every open member is such a signal; a case with a
  source issue still open, or one live asset among its signals, keeps its state;
  a case whose chosen remediation option names owner preconditions keeps its
  state too (#2947): the archive is the fix being applied, a person closes it;
- a case with an open gate decision whose gate waits for a person at the owning
  fleet's autonomy level (``full_gates``, or a ``wait`` pin) is never resolved by
  this pass (#3802): the close is proposed in the case history once and the
  person decides;
- the case is resolved ``not_exposed`` with the evidence ``asset archived`` or
  ``asset removed`` and raises ``ctem_case.resolved``; the history names the
  record (id, source) and the status read; each open decision item of the case
  (``ctem:<gate>:<case id>``) is cancelled with that reason.

:func:`reopen_misretired_cases` heals the closes of the earlier rule: a case the
platform resolved ``asset archived`` whose records carry no lifecycle marker
(an activity status only) is reopened, its members with it.

The caller commits and publishes the pending events.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The subject kind of the signals an inventory asset retires.
ASSET_SUBJECT = "asset"
#: The evidence written on the closed members and the resolved case.
ARCHIVED = "asset archived"
REMOVED = "asset removed"
#: The inventory tags that state a lifecycle end (``AssetEntry.tags``): the only proof of an archive.
LIFECYCLE_TAGS: tuple[str, ...] = ("archived", "decommissioned", "retired")
#: The activity statuses a source reports (``AssetEntry.status``): never a retirement on their own (#3802).
ACTIVITY_STATUSES: tuple[str, ...] = ("agentless", "inactive", "stale")
#: The resolution of a case whose asset left the inventory: nothing is exposed any more.
RESOLUTION = "not_exposed"
#: Most asset signals of open cases one pass reads.
PASS_BATCH = 2000
#: Most closed cases one heal pass reads.
HEAL_BATCH = 200
#: The result written on a decision item this pass cancelled.
CANCELLED_ITEM_RESULT = "Cancelled: CTEM case {case_id} resolved, {evidence} ({subject}): nothing is left to decide."
#: The outcome written on a timer this pass cancelled.
CANCELLED_TIMER_OUTCOME = "cancelled: CTEM case {case_id} resolved, {evidence}"
#: The lead of the case note that proposes a close a gate holds (#3802).
PROPOSED_CLOSE = "close proposed, the gate decides"
#: The option a proposed close adds to each open decision of the case, recommended (#4194).
PROPOSED_CLOSE_OPTION = "close_proposed"
#: Where the decision item keeps what the proposed close carries: evidence, reason, resolution (#4194).
PROPOSED_CLOSE_PAYLOAD = "proposed_close"
#: The result of the decision item whose person accepted the proposed close (#4194).
PROPOSED_CLOSE_RESULT = "Closed: CTEM case {case_id} resolved {resolution}, {evidence}, on the answer of {who}."
#: The reason of a heal reopen (#3802).
HEAL_REASON = "reopened: closed as asset archived on an activity status, no lifecycle fact in the inventory (#3802)"


@dataclass(frozen=True)
class RecordRead:
    """One inventory record as this pass reads it."""

    record_id: str
    source: str
    name_key: str
    external_key: str
    status: str = ""
    tags: tuple[str, ...] = ()
    asset_id: str = ""

    @property
    def lifecycle_ended(self) -> bool:
        """Whether the record states a lifecycle end (a tag), whatever its activity status."""
        return any(tag in LIFECYCLE_TAGS for tag in self.tags)


@dataclass(frozen=True)
class Retirement:
    """Why a subject is retired: the evidence and the record read."""

    evidence: str
    record_id: str
    source: str
    status: str

    def detail(self) -> str:
        return f"record {self.record_id or 'unknown'}, source {self.source or 'unknown'}, status {self.status or 'not stated'}"


def subject_key(value: Any) -> str:
    """The key an asset subject is matched on (the records' ``name_key``: whitespace folded, case-folded)."""
    return " ".join(str(value or "").split()).casefold()


def _tags(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(t).strip().lower() for t in value if str(t).strip())


#: The sources that state a code repository's lifecycle themselves (#4186): the code hosts.
CODE_HOST_SOURCES: frozenset[str] = frozenset({"github", "gitlab"})


def _silent_sibling(row: RecordRead, family: Iterable[RecordRead]) -> bool:
    """Whether *row* is a sibling that cannot keep a code repository alive (#4186).

    When a code host record of the asset (GitHub, GitLab) states a lifecycle end, it is the
    authority: a record of another source that states no lifecycle and no real activity (status
    ``active``) does not keep the asset alive. A code host record that states no end, or any
    record reporting ``active``, still does (#3802 sibling rule).
    """
    if row.lifecycle_ended or row.source in CODE_HOST_SOURCES or row.status == "active":
        return False
    return any(r.source in CODE_HOST_SOURCES and r.lifecycle_ended for r in family)


def retired_of(
    keys: Iterable[str],
    records: Iterable[RecordRead],
    deleted: Iterable[tuple[str, str, str]],
) -> dict[str, Retirement]:
    """``{key: retirement}`` of the keys the inventory retired. Pure.

    *records* are the live records that match a key and the records of the same
    assets (``asset_id``), *deleted* the ``(name key, record id, source)`` of the
    deleted records. A key with a live record is retired only when every record
    of its assets states a lifecycle end; an activity status alone never retires
    it. A key with none is retired only when a record of that name was deleted.
    """
    rows = list(records)
    by_key: dict[str, list[RecordRead]] = {}
    by_asset: dict[str, list[RecordRead]] = {}
    for row in rows:
        for key in {row.name_key, row.external_key} - {""}:
            by_key.setdefault(key, []).append(row)
        if row.asset_id:
            by_asset.setdefault(row.asset_id, []).append(row)
    gone: dict[str, tuple[str, str]] = {}
    for name_key, record_id, source in deleted:
        gone.setdefault(name_key, (record_id, source))
    out: dict[str, Retirement] = {}
    for key in dict.fromkeys(k for k in keys if k):
        held = by_key.get(key)
        if held:
            family = {r.record_id: r for r in held}
            for row in held:
                family.update({s.record_id: s for s in by_asset.get(row.asset_id, [])} if row.asset_id else {})
            if all(r.lifecycle_ended or _silent_sibling(r, family.values()) for r in family.values()):
                first = held[0]
                out[key] = Retirement(ARCHIVED, first.record_id, first.source, first.status)
        elif key in gone:
            record_id, source = gone[key]
            out[key] = Retirement(REMOVED, record_id, source, "deleted")
    return out


async def _retired(db: AsyncSession, organization_id: uuid.UUID, keys: list[str]) -> dict[str, Retirement]:
    from app.models.organization_asset_record import OrganizationAssetChange, OrganizationAssetRecord

    if not keys:
        return {}
    rec = OrganizationAssetRecord
    columns = (
        rec.id,
        rec.source,
        rec.name_key,
        func.lower(rec.external_id),
        rec.fields["status"].astext,
        rec.fields["tags"],
        rec.asset_id,
    )

    def read(rows: Iterable[Any]) -> list[RecordRead]:
        return [
            RecordRead(
                record_id=str(rid),
                source=str(source or ""),
                name_key=str(name_key or ""),
                external_key=str(external_key or ""),
                status=str(status or "").strip().lower(),
                tags=_tags(tags),
                asset_id=str(asset_id) if asset_id else "",
            )
            for rid, source, name_key, external_key, status, tags, asset_id in rows
        ]

    records = read(
        (
            await db.execute(
                select(*columns).where(
                    rec.organization_id == organization_id,
                    or_(rec.name_key.in_(keys), func.lower(rec.external_id).in_(keys)),
                )
            )
        ).all()
    )
    seen = {r.record_id for r in records}
    assets = list({r.asset_id for r in records if r.asset_id})
    if assets:
        # The other records of the same assets (another source, another name): one of them alive keeps it (#3802).
        siblings = read(
            (
                await db.execute(
                    select(*columns).where(
                        rec.organization_id == organization_id,
                        rec.asset_id.in_([uuid.UUID(a) for a in assets]),
                    )
                )
            ).all()
        )
        records.extend(r for r in siblings if r.record_id not in seen)
    held = {k for r in records for k in (r.name_key, r.external_key)}
    missing = [k for k in keys if k not in held]
    deleted: list[tuple[str, str, str]] = []
    if missing:
        change = OrganizationAssetChange
        name = func.lower(change.before["name"].astext)
        deleted = [
            (str(row[0]), str(row[1]), str(row[2] or ""))
            for row in (
                await db.execute(
                    select(name, change.entity_id, change.before["source"].astext)
                    .where(
                        change.organization_id == organization_id,
                        change.entity == "record",
                        change.op == "delete",
                        name.in_(missing),
                    )
                    .order_by(change.at.desc())
                )
            ).all()
            if row[0]
        ]
    return retired_of(keys, records, deleted)


async def _cancel_decisions(db: AsyncSession, case: CtemCase, *, evidence: str, subject: str, now: datetime) -> int:
    """Cancel the case's open items and armed timers, as a delete and a person's close do (#2494).

    The platform closed the case: its open evidence requests are answered as obsolete, as
    every other system close does (#3560).
    """
    from app.services.ctem_case_delete import cancel_case_work
    from app.services.ctem_cases_store import answer_open_evidence_requests

    items, _ = await cancel_case_work(
        db,
        case,
        item_result=CANCELLED_ITEM_RESULT.format(case_id=case.id, evidence=evidence, subject=subject[:200]),
        timer_outcome=CANCELLED_TIMER_OUTCOME.format(case_id=case.id, evidence=evidence),
        now=now,
        # A resolve on a retired asset closes the case: its loop item counts (#3251).
        count_decision=True,
    )
    await answer_open_evidence_requests(db, case, now=now)
    return len(items)


async def _preconditions_owed(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether the remediation option chosen on the case names owner preconditions (#2947)."""
    from app.services.ctem_ticketing import remediation_preconditions

    return bool(await remediation_preconditions(db, case_id))


async def _open_gate(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether a decision of the case waits for a person: an open ``ctem:`` item, its own or grouped."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_case_stall import GATE_KEY_PREFIX
    from app.services.ctem_decision_groups import GROUPED_REASON_LEAD

    row = (
        await db.execute(
            select(WorkItem.id)
            .where(
                or_(WorkItem.needs_human.is_(True), WorkItem.blocked_reason.like(f"{GROUPED_REASON_LEAD}%")),
                WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                WorkItem.correlation_key.like(f"{GATE_KEY_PREFIX}%"),
                WorkItem.correlation_key.like(f"%{case_id}"),
            )
            .limit(1)
        )
    ).first()
    return row is not None


async def _autonomy_waits(db: AsyncSession, case: CtemCase) -> bool:
    """Whether the remediation decision gate waits for a person at the owning fleet's level (fail closed).

    The level is the one of the fleet that owns the case (its trigger path, #3611), as the
    decision tool reads it; no fleet, an unreadable catalog or an undeclared gate: it waits.
    """
    from app.services import ctem_case_routing
    from app.services import ctem_remediation_decision as decision_rules
    from app.services.fleet_autonomy import fleet_autonomy_for_run, gate_waits

    try:
        async with db.begin_nested():
            owner = await ctem_case_routing.owner_view(db, case)
    except Exception:
        logger.warning("CTEM case %s: owning fleet unreadable, its gate holds", case.id, exc_info=True)
        return True
    fleet_id = owner.get("fleet_id")
    if not fleet_id:
        return True
    found = await fleet_autonomy_for_run(db, fleet_id)
    if not found:
        return True
    level, gates = found
    gate = next((g for g in gates if g.get("key") == decision_rules.GATE_KEY), None)
    return True if gate is None else gate_waits(level, gate)


async def _reopened_ungated(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether *case_id* was reopened and no ``ctem:`` decision was filed since (#4231).

    A close cancels the case's decisions; the reopen raises ``ctem_case.reopened`` and the owning
    loop files fresh ones. Until it has, the reopened case counts as gated: a sweep running seconds
    after the reopen proposes its close instead of closing it with nobody asked.
    """
    from app.models.ctem_case import CLOSED_STATES
    from app.models.work_item import WorkItem
    from app.services.ctem_case_stall import GATE_KEY_PREFIX

    reopened = (
        await db.execute(
            select(func.max(CtemCaseEvent.at)).where(
                CtemCaseEvent.case_id == case_id,
                CtemCaseEvent.kind == "state",
                CtemCaseEvent.from_value.in_(CLOSED_STATES),
                CtemCaseEvent.to_value.in_(OPEN_STATES),
            )
        )
    ).scalar()
    if reopened is None:
        return False
    filed = (
        await db.execute(
            select(WorkItem.id)
            .where(
                WorkItem.correlation_key.like(f"{GATE_KEY_PREFIX}%"),
                WorkItem.correlation_key.like(f"%{case_id}"),
                WorkItem.created_at >= reopened,
            )
            .limit(1)
        )
    ).first()
    return filed is None


async def _gate_holds(db: AsyncSession, case: CtemCase) -> bool:
    """Whether an automatic close of *case* must go through its open gate (#3802).

    A reopened case whose loop has filed no decision since the reopen holds as if gated (#4231).
    """
    gated = await _open_gate(db, case.id) or await _reopened_ungated(db, case.id)
    return gated and await _autonomy_waits(db, case)


async def _propose_close(db: AsyncSession, case: CtemCase, *, reason: str, evidence: str, now: datetime) -> bool:
    """Write the proposed close in the case history once (the same text is never written twice)."""
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    text = f"{PROPOSED_CLOSE}: {reason}"
    known = (
        await db.execute(
            select(CtemCaseEvent.id)
            .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "note", CtemCaseEvent.reason == text)
            .limit(1)
        )
    ).first()
    if known is not None:
        return False
    db.add(loop._event(case.id, rules.SYSTEM_ACTOR, "note", now, reason=text, evidence=evidence))
    return True


async def _open_decisions(db: AsyncSession, case_id: uuid.UUID) -> list[Any]:
    """The open ``ctem:<gate>:<case id>`` items of the case that wait for a person on their own card."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_case_stall import GATE_KEY_PREFIX
    from app.services.ctem_decision_groups import GROUPED_REASON_LEAD

    rows = await db.execute(
        select(WorkItem)
        .where(
            WorkItem.needs_human.is_(True),
            or_(WorkItem.blocked_reason.is_(None), WorkItem.blocked_reason.not_like(f"{GROUPED_REASON_LEAD}%")),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            WorkItem.correlation_key.like(f"{GATE_KEY_PREFIX}%"),
            WorkItem.correlation_key.like(f"%{case_id}"),
        )
        .with_for_update()
    )
    return list(rows.scalars())


def close_option(*, evidence: str, reason: str, resolution: str) -> dict[str, str]:
    """The close option a proposed close adds to a decision (#4194): what the sweep concluded, in plain words."""
    from app.services.decision_ask import MAX_EFFECT_CHARS, MAX_LABEL_CHARS

    label = f"Close: {evidence}"[:MAX_LABEL_CHARS]
    effect = f"Resolves the case {resolution.replace('_', ' ')}, its other decisions cancelled. {reason}"
    return {"key": PROPOSED_CLOSE_OPTION, "label": label, "effect": effect[:MAX_EFFECT_CHARS]}


def with_close_option(ask: Any, option: dict[str, str]) -> dict[str, Any] | None:
    """*ask* with the close *option* recommended, ``None`` when it already offers it (pure, #4194).

    A full ask (``decision_ask.MAX_OPTIONS``) gives up its last option for it: the person
    always sees the close the platform concluded.
    """
    from app.services.decision_ask import MAX_OPTIONS

    if not isinstance(ask, dict) or not ask.get("question"):
        # A legacy decision with no structured ask keeps its card; the history note proposes the close.
        return None
    base = dict(ask)
    options = [o for o in base.get("options") or [] if isinstance(o, dict)]
    if any(str(o.get("key", "")).casefold() == PROPOSED_CLOSE_OPTION for o in options):
        return None
    options = [*options[: MAX_OPTIONS - 1], option]
    base["options"] = options
    base["recommendation"] = PROPOSED_CLOSE_OPTION
    return base


async def offer_close_on_decisions(
    db: AsyncSession, case: CtemCase, *, reason: str, evidence: str, resolution: str
) -> int:
    """Add the proposed close, recommended, to every open decision of *case*; how many decisions changed (#4194).

    Idempotent: a decision that already offers it is left as it is, so a second sweep adds
    nothing and a case proposed before the fix gets it at the next sweep. A grouped decision
    is offered it when it goes back to its own card.
    """
    option = close_option(evidence=evidence, reason=reason, resolution=resolution)
    changed = 0
    for item in await _open_decisions(db, case.id):
        ask = with_close_option(item.ask, option)
        if ask is None:
            continue
        item.ask = ask
        item.payload = {
            **(item.payload or {}),
            PROPOSED_CLOSE_PAYLOAD: {"evidence": evidence, "reason": reason, "resolution": resolution},
        }
        changed += 1
    return changed


async def propose_close(
    db: AsyncSession, case: CtemCase, *, reason: str, evidence: str, resolution: str, now: datetime
) -> bool:
    """The close a held gate decides (#3802, #4194): the history note once, the close option on every open decision."""
    noted = await _propose_close(db, case, reason=reason, evidence=evidence, now=now)
    offered = await offer_close_on_decisions(db, case, reason=reason, evidence=evidence, resolution=resolution)
    return noted or offered > 0


async def apply_proposed_close(
    db: AsyncSession, item: Any, *, answered_by: str, now: datetime, events: Any = None
) -> bool:
    """Close the case of *item* on a person's answer with the proposed close (#4194); whether it closed.

    The sweep's own close, on the person's answer: every open signal member closed with the
    evidence, the case resolved with the proposed resolution, its other decisions and timers
    cancelled (:func:`_cancel_decisions`, the close path every system close takes), the gate
    answer written on the history and ``ctem_case.resolved`` queued on *events*. *item* ends
    done. A case already closed, or an item without the proposed close, closes nothing.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.work_item_ctem_case import case_id_of

    proposed = (item.payload or {}).get(PROPOSED_CLOSE_PAYLOAD)
    case_id = case_id_of(item.correlation_key, item.payload)
    if not isinstance(proposed, dict) or case_id is None:
        return False
    case = await loop.locked_case(db, case_id)
    if case is None or case.state not in OPEN_STATES:
        return False
    evidence = str(proposed.get("evidence") or "")[:300]
    reason = str(proposed.get("reason") or evidence)[:300]
    resolution = str(proposed.get("resolution") or rules.NOT_RELEVANT)
    who = answered_by or "a person"
    # The history names who accepted the close and on which decision.
    db.add(
        loop._event(
            case.id,
            rules.SYSTEM_ACTOR,
            "note",
            now,
            reason=f"close accepted by {who} on {item.correlation_key}"[:300],
            evidence=evidence,
        )
    )
    members = list(
        (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))))
        .scalars()
        .all()
    )
    for member in members:
        member.open = False
        db.add(
            loop._event(
                case.id,
                rules.SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{member.source}:{member.external_id}",
                evidence=evidence,
                reason=reason,
            )
        )
    db.add(loop._transition(case, "resolved", now, reason=f"{reason} (accepted by {who})"[:300], evidence=evidence))
    case.resolution_kind = resolution
    # This item is the answer: it ends done, never cancelled with the others.
    item.status = "done"
    item.completed_at = now
    item.result = PROPOSED_CLOSE_RESULT.format(case_id=case.id, resolution=resolution, evidence=evidence, who=who)
    await db.flush()
    await _cancel_decisions(db, case, evidence=evidence, subject=reason, now=now)
    if events is not None:
        events.add(
            loop.CASE_RESOLVED,
            loop.case_data(case),
            loop._event_id(loop.CASE_RESOLVED, case, f"proposed:{now.isoformat()}"),
        )
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)
    return True


def _reason(retirement: Retirement, subject: str) -> str:
    return f"{retirement.evidence}: {subject} ({retirement.detail()})"[:300]


async def close_retired_asset_cases(
    db: AsyncSession, *, events: Any = None, now: datetime | None = None, deadline: float | None = None
) -> int:
    """Resolve the open cases whose every open member is a signal on an archived or removed asset.

    Heals the closes of the earlier activity-status rule first (:func:`reopen_misretired_cases`).
    Answers how many cases were resolved. The caller commits and publishes *events*
    (a ``ctem_case_loop.PendingEvents``). With *deadline* (a ``time.monotonic()`` value, #4094) the
    pass stops before the next inventory read or case past it; what it did not reach waits for the
    next sweep.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    now = now or datetime.now(UTC)
    await reopen_misretired_cases(db, events=events, now=now)
    signals = list(
        (
            await db.execute(
                select(CtemSignal)
                .join(CtemCase, CtemCase.id == CtemSignal.case_id)
                .where(
                    CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False), CtemSignal.subject_kind == ASSET_SUBJECT
                )
                .limit(PASS_BATCH)
            )
        )
        .scalars()
        .all()
    )
    if not signals:
        return 0
    by_org: dict[uuid.UUID, list[CtemSignal]] = {}
    for signal in signals:
        by_org.setdefault(signal.organization_id, []).append(signal)
    retired_signal: dict[str, tuple[Retirement, str]] = {}
    for organization_id, rows in by_org.items():
        if loop._past_deadline(deadline):
            break
        retired = await _retired(db, organization_id, list(dict.fromkeys(subject_key(s.subject_ref) for s in rows)))
        for signal in rows:
            hit = retired.get(subject_key(signal.subject_ref))
            if hit:
                retired_signal[str(signal.id)] = (hit, signal.subject_ref)
    if not retired_signal:
        return 0
    case_ids = list(dict.fromkeys(s.case_id for s in signals if str(s.id) in retired_signal and s.case_id))
    resolved = 0
    for case_id in case_ids:
        if loop._past_deadline(deadline):
            logger.info("CTEM retired close: the sweep reached its deadline; the cases left wait for the next sweep")
            break
        members = list(
            (
                await db.execute(
                    select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))
                )
            )
            .scalars()
            .all()
        )
        if not members or any(m.source != loop.SIGNAL_SOURCE or m.external_id not in retired_signal for m in members):
            continue
        case = await loop.locked_case(db, case_id)
        if case is None or case.state not in OPEN_STATES:
            continue
        if await _preconditions_owed(db, case.id):
            # #2947: an archive chosen on an option with owner preconditions (no secrets left, ...) is
            # not proof of resolution: the archive state alone never closes it, a person does.
            logger.info("CTEM case %s kept open: its remediation option has preconditions", case.id)
            continue
        found = [retired_signal[m.external_id] for m in members]
        evidence = REMOVED if all(r.evidence == REMOVED for r, _ in found) else ARCHIVED
        subject = ", ".join(dict.fromkeys(s for _, s in found))
        reason = _reason(found[0][0], subject) if len(found) == 1 else f"{evidence}: {subject}"[:300]
        if await _gate_holds(db, case):
            # #3802: a gate that waits for a person is never bypassed: the close is proposed, the person decides.
            if await propose_close(db, case, reason=reason, evidence=evidence, resolution=RESOLUTION, now=now):
                logger.info("CTEM case %s: close proposed to its gate (%s)", case.id, reason)
            continue
        for member, (retirement, member_subject) in zip(members, found, strict=True):
            member.open = False
            db.add(
                loop._event(
                    case.id,
                    rules.SYSTEM_ACTOR,
                    "issue_closed",
                    now,
                    issue=f"{loop.SIGNAL_SOURCE}:{member.external_id}",
                    evidence=retirement.evidence,
                    reason=_reason(retirement, member_subject),
                )
            )
        db.add(loop._transition(case, "resolved", now, reason=reason, evidence=evidence))
        case.resolution_kind = RESOLUTION
        cancelled = await _cancel_decisions(db, case, evidence=evidence, subject=subject, now=now)
        resolved += 1
        logger.info("CTEM case %s resolved: %s, %d decision(s) cancelled", case.id, reason, cancelled)
        if events is not None:
            events.add(
                loop.CASE_RESOLVED,
                loop.case_data(case),
                loop._event_id(loop.CASE_RESOLVED, case, f"retired:{now.isoformat()}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if resolved:
        await db.flush()
    return resolved


def _signal_id(issue: str | None) -> uuid.UUID | None:
    prefix = "signal:"
    if not issue or not issue.startswith(prefix):
        return None
    try:
        return uuid.UUID(issue[len(prefix) :])
    except ValueError:
        return None


async def reopen_misretired_cases(db: AsyncSession, *, events: Any = None, now: datetime | None = None) -> int:
    """Reopen the cases the platform resolved ``asset archived`` without a lifecycle fact (#3802); how many.

    A case whose last state event is that system resolve, and one of whose closed members names
    a subject the inventory does not retire under the lifecycle rule (an activity status only),
    reopens to :func:`ctem_case_status.reopen_target` with those members. A case closed since by
    anything else, or whose asset is archived indeed, stays closed. The decision items the close
    cancelled are not refiled: the reopen raises ``ctem_case.reopened`` and the owning loop runs.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_case_status as case_status
    from app.services import ctem_cases as rules

    now = now or datetime.now(UTC)
    ids = [
        row[0]
        for row in (
            await db.execute(
                select(CtemCaseEvent.case_id)
                .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
                .where(
                    CtemCaseEvent.kind == "state",
                    CtemCaseEvent.to_value == "resolved",
                    CtemCaseEvent.evidence == ARCHIVED,
                    CtemCaseEvent.actor == rules.SYSTEM_ACTOR,
                    CtemCase.state == "resolved",
                    CtemCase.resolution_kind == RESOLUTION,
                    CtemCase.demo.is_(False),
                )
                .distinct()
                .limit(HEAL_BATCH)
            )
        ).all()
    ]
    reopened = 0
    for case_id in ids:
        last = (
            await db.execute(
                select(CtemCaseEvent)
                .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "state")
                .order_by(CtemCaseEvent.at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if last is None or last.to_value != "resolved" or last.evidence != ARCHIVED:
            continue
        closed = {
            sid
            for (issue,) in (
                await db.execute(
                    select(CtemCaseEvent.issue).where(
                        CtemCaseEvent.case_id == case_id,
                        CtemCaseEvent.kind == "issue_closed",
                        CtemCaseEvent.evidence == ARCHIVED,
                    )
                )
            ).all()
            if (sid := _signal_id(issue)) is not None
        }
        if not closed:
            continue
        signals = list((await db.execute(select(CtemSignal).where(CtemSignal.id.in_(closed)))).scalars().all())
        if not signals:
            continue
        retired = await _retired(
            db, signals[0].organization_id, list(dict.fromkeys(subject_key(s.subject_ref) for s in signals))
        )
        wrong = [s for s in signals if subject_key(s.subject_ref) not in retired]
        if not wrong:
            continue
        case = await loop.locked_case(db, case_id)
        if case is None or case.state != "resolved":
            continue
        db.add(loop._transition(case, case_status.reopen_target(case), now, reason=HEAL_REASON))
        case.resolution_kind = None
        wanted = {str(s.id) for s in signals}
        members = (
            (
                await db.execute(
                    select(CtemCaseIssue).where(
                        CtemCaseIssue.case_id == case_id,
                        CtemCaseIssue.source == loop.SIGNAL_SOURCE,
                        CtemCaseIssue.external_id.in_(wanted),
                        CtemCaseIssue.open.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        for member in members:
            member.open = True
            db.add(
                loop._event(
                    case.id,
                    rules.SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{loop.SIGNAL_SOURCE}:{member.external_id}",
                    reason=HEAL_REASON[:300],
                )
            )
        reopened += 1
        logger.info("CTEM case %s reopened: %s", case.id, HEAL_REASON)
        if events is not None:
            events.add(
                loop.CASE_REOPENED, loop.case_data(case), loop._event_id(loop.CASE_REOPENED, case, f"heal:{last.id}")
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if reopened:
        await db.flush()
    return reopened


__all__ = [
    "ACTIVITY_STATUSES",
    "ARCHIVED",
    "LIFECYCLE_TAGS",
    "REMOVED",
    "RESOLUTION",
    "RecordRead",
    "Retirement",
    "close_retired_asset_cases",
    "reopen_misretired_cases",
    "retired_of",
    "subject_key",
]
