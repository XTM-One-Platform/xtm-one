# SPDX-License-Identifier: Apache-2.0

"""Close the CTEM cases of an asset the inventory archived or removed (ctem-autoresolve-archived-asset).

A case opened from asset signals (control decay, blind spot, an exposure of a
host) stayed open, and its validation gate kept asking a person to test the
asset, after the asset left the inventory (an archived code repository, a
retired host, a deleted record). This pass, run by the scheduled case sweep
(:func:`app.services.ctem.scheduling.case_sweep.sweep`), closes them on a deterministic read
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
- a code finding (``subject_kind`` ``code``: a Dependabot, code scanning or secret
  scanning alert) names its repository in its evidence (``repository``): it is
  retired when that repository is (#4330), so an archived repository's alerts end
  with it and never wait for a re-test GitHub refuses to read;
- an asset a repository owns (a CI workflow, named ``<owner>/<repo>: <workflow>``
  by the code collectors) is retired with its archived or removed repository when
  its own records, if any, are source code only (#4330);
- a case is resolved only when every open member is such a signal; a case with a
  source issue still open, or one live asset among its signals, keeps its state,
  and its retired members are closed one by one (``issue_closed``, the same
  evidence; #4330): a member close is not a resolution, so it waits for no gate
  and the case's open decisions stay open; a first-measurement roll-up recounts
  the assets in its title;
  a case whose chosen remediation option names owner preconditions keeps its
  state too (#2947): the archive is the fix being applied, a person closes it;
- a case with an open gate decision whose gate waits for a person at the owning
  fleet's autonomy level (``full_gates``, or a ``wait`` pin) is resolved by this
  pass only on a lifecycle tag its source wrote (``asset archived``: the code
  host's archive flag, #4381 and the #4330 ruling), its held decisions cancelled
  with the evidence and the read time; a removal (a deleted record in the change
  log) is proposed in the case history once and the person decides (#3802);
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
import re
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, String, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import (
    case_delete,
    case_status,
    case_topics,
    close_cancel,
    decision_notes,
    decision_route,
    first_measurement,
    gate_answers,
    gate_keys,
    gate_pairs,
    remediation_preconditions,
)
from app.services.ctem.cases import case_routing as ctem_case_routing
from app.services.ctem.core import batched_reads, member_signal, sweep_round, system_actor
from app.services.ctem.core import deadline as ctem_deadline
from app.services.ctem.risks import case_events, close_reasons
from app.services.ctem.scoping import (
    case_history,
    open_cases,
    pending_events,
    person_choice,
    same_upgrade,
    stale_decisions,
)
from app.services.ctem.signals import case_link
from app.services.inventory import asset_retention

if TYPE_CHECKING:
    from app.services.ctem.core.sweep_round import PassRun

logger = logging.getLogger(__name__)

#: The subject kind of the signals an inventory asset retires.
ASSET_SUBJECT = "asset"
#: The subject kind of a code finding on a repository (Dependabot, code scanning, secret scanning; #4330).
CODE_SUBJECT = "code"
#: The only category of the assets a repository may own and retire with it (its CI workflows, #4330).
SOURCE_CODE = "source_code"
#: A repository full name as a subject key: ``owner/name`` (GitLab: ``group/sub/name``).
_REPOSITORY_NAME = re.compile(r"[^\s/:]+(?:/[^\s/:]+)+")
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
#: How the history note of a proposed close a person accepted begins (#4194).
CLOSE_ACCEPTED_LEAD = "close accepted by "
#: What the cancelled decision of a case resolved through a held gate on its source's lifecycle fact says (#4381).
SOURCE_CLOSE = "closed on its source's evidence through the held gate (#4381)"
#: What the cancelled decision of a decommission case says once the inventory removed its unseen asset (#7459).
UNSEEN_CLOSE = "removed from the inventory: no source had seen it (#7459)"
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
    #: The repository whose end retires this subject (an asset it owns, #4330), empty for the subject's own.
    owner: str = ""
    #: Whether the inventory removed it because no source had seen it for too long (#7459).
    unseen: bool = False

    def detail(self) -> str:
        text = f"record {self.record_id or 'unknown'}, source {self.source or 'unknown'}, status {self.status or 'not stated'}"
        return f"{text}, owned by repository {self.owner}" if self.owner else text


def subject_key(value: Any) -> str:
    """The key an asset subject is matched on (the records' ``name_key``: whitespace folded, case-folded)."""
    return " ".join(str(value or "").split()).casefold()


def signal_key(subject_kind: Any, subject_ref: Any, evidence: Any) -> str:
    """The key a signal is retired on (pure): its subject, or the repository of a code finding (#4330).

    A code finding's subject is the package or the rule; the asset it sits on is the repository its
    evidence names (``repository``, ``owner/name``). Empty when a code finding names none.
    """
    if subject_kind == CODE_SUBJECT:
        facts = evidence if isinstance(evidence, dict) else {}
        repository = str(facts.get("repository") or "").strip()
        return subject_key(repository) if "/" in repository else ""
    return subject_key(subject_ref)


def owning_repository(key: str) -> str:
    """The repository an asset key names as its owner (pure, #4330), empty when none.

    The code collectors name an asset a repository owns ``<owner>/<repo>: <label>`` (a GitHub
    Actions workflow: ``acme/app: CI`` or ``acme/app: CI (ci.yml)``).
    """
    head, sep, tail = key.partition(": ")
    head = head.strip()
    if not sep or not tail.strip() or not _REPOSITORY_NAME.fullmatch(head):
        return ""
    return head


def owned_retired_of(
    keys: Iterable[str], owners: dict[str, Retirement], categories: dict[str, set[str]]
) -> dict[str, Retirement]:
    """``{key: retirement}`` of the keys an archived or removed repository owns (pure, #4330).

    *owners* are the retirements of the repositories (by key), *categories* the categories of each
    key's own records. A key whose records name anything but source code is never retired this way:
    a host or a service named like a repository keeps its own lifecycle.
    """
    out: dict[str, Retirement] = {}
    for key in dict.fromkeys(k for k in keys if k):
        repository = owning_repository(key)
        hit = owners.get(repository) if repository else None
        if hit is None or categories.get(key, set()) - {SOURCE_CODE}:
            continue
        out[key] = Retirement(hit.evidence, hit.record_id, hit.source, hit.status, owner=repository, unseen=hit.unseen)
    return out


def _tags(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(t).strip().lower() for t in value if str(t).strip())


def _silent_sibling(row: RecordRead, family: Iterable[RecordRead]) -> bool:
    """Whether *row* is a sibling that cannot keep a code repository alive (#4186).

    When a code host record of the asset (a source of the code connector, #6760) states a lifecycle
    end, it is the authority: a record of another source that states no lifecycle and no real activity
    (status ``active``) does not keep the asset alive. A code host record that states no end, or any
    record reporting ``active``, still does (#3802 sibling rule).
    """
    from app.services.inventory.connectors import code

    if row.lifecycle_ended or row.source in code.SOURCES or row.status == "active":
        return False
    return any(r.source in code.SOURCES and r.lifecycle_ended for r in family)


def retired_of(
    keys: Iterable[str],
    records: Iterable[RecordRead],
    deleted: Iterable[tuple[str, str, str]],
    unseen: Collection[str] = (),
) -> dict[str, Retirement]:
    """``{key: retirement}`` of the keys the inventory retired. Pure.

    *records* are the live records that match a key and the records of the same
    assets (``asset_id``), *deleted* the ``(name key, record id, source)`` of the
    deleted records. A key with a live record is retired only when every record
    of its assets states a lifecycle end; an activity status alone never retires
    it. A key with none is retired only when a record of that name was deleted.
    *unseen* names the deleted records the inventory removed by itself (#7459).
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
                out[key] = Retirement(close_reasons.ARCHIVED, first.record_id, first.source, first.status)
        elif key in gone:
            record_id, source = gone[key]
            out[key] = Retirement(REMOVED, record_id, source, "deleted", unseen=record_id in unseen)
    return out


async def _retired(db: AsyncSession, organization_id: uuid.UUID, keys: list[str]) -> dict[str, Retirement]:
    """The retirements of *keys*: their own records first, then the repository that owns them (#4330)."""
    from app.models.organization_asset_record import OrganizationAssetRecord

    out = await _retired_own(db, organization_id, keys)
    owned = [k for k in keys if k and k not in out and owning_repository(k)]
    if not owned:
        return out
    owners = await _retired_own(db, organization_id, list(dict.fromkeys(owning_repository(k) for k in owned)))
    if not owners:
        return out
    rec = OrganizationAssetRecord
    categories: dict[str, set[str]] = {}
    for name_key, category in (
        await db.execute(
            select(rec.name_key, rec.category).where(rec.organization_id == organization_id, rec.name_key.in_(owned))
        )
    ).all():
        categories.setdefault(str(name_key), set()).add(str(category or ""))
    out.update(owned_retired_of(owned, owners, categories))
    return out


async def _retired_own(db: AsyncSession, organization_id: uuid.UUID, keys: list[str]) -> dict[str, Retirement]:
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
    unseen: set[str] = set()
    if missing:
        change = OrganizationAssetChange
        name = func.lower(change.before["name"].astext)
        gone = [
            row
            for row in (
                await db.execute(
                    select(name, change.entity_id, change.before["source"].astext, change.origin)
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
        deleted = [(str(row[0]), str(row[1]), str(row[2] or "")) for row in gone]
        unseen = {str(row[1]) for row in gone if row[3] == asset_retention.ORIGIN}
    return retired_of(keys, records, deleted, unseen)


async def _cancel_decisions(db: AsyncSession, case: CtemCase, *, evidence: str, subject: str, now: datetime) -> int:
    """Cancel the case's open items and armed timers, as a delete and a person's close do (#2494).

    The platform closed the case: its open evidence requests are answered as obsolete, as
    every other system close does (#3560), and every gate still waiting gets its closing
    answer, option ``closed_with_case`` (#4677), as ``cancel_on_close`` writes it.
    """
    items, _ = await case_delete.cancel_case_work(
        db,
        case,
        item_result=CANCELLED_ITEM_RESULT.format(case_id=case.id, evidence=evidence, subject=subject[:200]),
        timer_outcome=CANCELLED_TIMER_OUTCOME.format(case_id=case.id, evidence=evidence),
        now=now,
        # A resolve on a retired asset closes the case: its loop item counts (#3251).
        count_decision=True,
        # Both callers move the case to resolved: a PIR desk draft card goes to the desk,
        # never cancelled with the case, as on a person's close (#5660).
        ended="moved to resolved",
    )
    await close_cancel.answer_open_evidence_requests(db, case, now=now)
    # A closed case waits on nobody (#4677): the retired-asset and drift closes pair too.
    await gate_answers.pair_waits_on_close(db, case, now=now)
    return len(items)


async def _preconditions_owed(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether the remediation option chosen on the case names owner preconditions (#2947)."""
    return bool(await remediation_preconditions.remediation_preconditions(db, case_id))


async def _open_gate(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether a decision of the case waits for a person: an open ``ctem:`` item, its own or grouped."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    row = (
        await db.execute(
            select(WorkItem.id)
            .where(
                or_(
                    WorkItem.needs_human.is_(True),
                    WorkItem.blocked_reason.like(f"{stale_decisions.GROUPED_REASON_LEAD}%"),
                ),
                WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                WorkItem.correlation_key.like(f"{gate_keys.GATE_KEY_PREFIX}%"),
                WorkItem.correlation_key.like(f"%{case_id}"),
            )
            .limit(1)
        )
    ).first()
    return row is not None


async def _open_decision(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether a decision of the gate catalog waits for a person on *case_id*, whatever the fleet's level (#7451).

    A card is filed at a level that does not wait too: a pinned gate, a loss above the threshold or unknown, a
    change past the case, an irreversible option. An evidence request or any other ``ctem:`` card is no decision:
    it holds a close at a level that waits only (:func:`_open_gate`). A grouped decision counts while the card
    of its group still waits: nobody can answer the member of a group that ended.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    group = aliased(WorkItem)
    waiting_group = select(group.id).where(
        WorkItem.blocked_reason == literal(stale_decisions.GROUPED_REASON_LEAD, String) + cast(group.id, String),
        group.needs_human.is_(True),
        group.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
    )
    row = (
        await db.execute(
            select(WorkItem.id)
            .where(
                or_(WorkItem.needs_human.is_(True), waiting_group.exists()),
                WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                WorkItem.correlation_key.in_([f"{prefix}{case_id}" for prefix in decision_route.CASE_GATE_PREFIXES]),
            )
            .limit(1)
        )
    ).first()
    return row is not None


async def autonomy_waits(db: AsyncSession, case: CtemCase, gate_key: str | None = None) -> bool:
    """Whether *gate_key* (default: the remediation decision) waits for a person at the owning fleet's level.

    The level is the one of the fleet that owns the case (its trigger path, #3611), as the
    decision tool reads it; no fleet, an unreadable catalog or an undeclared gate: it waits (fail closed).
    """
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
    gate = next((g for g in gates if g.get("key") == (gate_key or decision_notes.GATE_KEY)), None)
    return True if gate is None else gate_waits(level, gate)


async def _reopened_ungated(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether *case_id* was reopened and no ``ctem:`` decision was filed since (#4231).

    A close cancels the case's decisions; the reopen raises ``ctem_case.reopened`` and the owning
    loop files fresh ones. Until it has, the reopened case counts as gated: a sweep running seconds
    after the reopen proposes its close instead of closing it with nobody asked.
    """
    from app.models.ctem_case import CLOSED_STATES
    from app.models.work_item import WorkItem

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
                WorkItem.correlation_key.like(f"{gate_keys.GATE_KEY_PREFIX}%"),
                WorkItem.correlation_key.like(f"%{case_id}"),
                WorkItem.created_at >= reopened,
            )
            .limit(1)
        )
    ).first()
    return filed is None


#: The gate keys an approved validation is recorded under (the F1 launch key is its legacy form, #4655).
VALIDATION_GATES: tuple[str, ...] = ("ctem.validation.non_readonly", "ctem:f1:launch")


def _aware_at(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def validation_pending(events: Iterable[Any], validations: Any) -> bool:
    """Whether a person approved a validation of the case that has not run yet (#5144). Pure.

    The newest ``gate`` event of the validation gate is ``answered`` with an option that starts
    work (``gate_answers.starts_work``), and no validation entry of the case is as new as
    that answer: the approved check is owed, its result decides the case.
    """
    # The ended wait of a merged case never hides the approval of this one (#7441).
    gates = gate_pairs.without_item_ends(
        e for e in events if getattr(e, "kind", None) == "gate" and getattr(e, "from_value", None) in VALIDATION_GATES
    )
    if not gates:
        return False
    newest = max(gates, key=lambda e: _aware_at(getattr(e, "at", None)) or datetime.min.replace(tzinfo=UTC))
    if getattr(newest, "to_value", None) != "answered" or not gate_answers.starts_work(
        getattr(newest, "evidence", None)
    ):
        return False
    answered = _aware_at(getattr(newest, "at", None))
    for entry in validations or []:
        at = _aware_at(entry.get("at")) if isinstance(entry, dict) else None
        if at is not None and (answered is None or at >= answered):
            return False
    return True


async def _validation_owed(db: AsyncSession, case: CtemCase) -> bool:
    """Whether *case* waits for a validation a person approved (#5144): see :func:`validation_pending`."""
    events = (
        (
            await db.execute(
                select(CtemCaseEvent).where(
                    CtemCaseEvent.case_id == case.id,
                    CtemCaseEvent.kind == "gate",
                    CtemCaseEvent.from_value.in_(VALIDATION_GATES),
                )
            )
        )
        .scalars()
        .all()
    )
    return validation_pending(events, case.validations)


async def _gate_holds(db: AsyncSession, case: CtemCase) -> bool:
    """Whether an automatic close of *case* must go through its open gate (#3802).

    A decision filed for a person holds whatever the fleet's level (#7451): the level says whether a gate waits
    when it is reached, never that a card already waiting may be answered for its person. A reopened case whose
    loop has filed no decision since the reopen holds as if gated (#4231), at a level that waits only.
    """
    if await _open_gate(db, case.id):
        return await _open_decision(db, case.id) or await autonomy_waits(db, case)
    return await _reopened_ungated(db, case.id) and await autonomy_waits(db, case)


async def _propose_close(db: AsyncSession, case: CtemCase, *, reason: str, evidence: str, now: datetime) -> bool:
    """Write the proposed close in the case history once (the same text is never written twice)."""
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
    db.add(case_events.case_event(case.id, system_actor.SYSTEM_ACTOR, "note", now, reason=text, evidence=evidence))
    return True


def _waits_on_its_card(case_id: uuid.UUID) -> tuple[Any, ...]:
    """The open ``ctem:<gate>:<case id>`` items of the case that wait for a person on their own card (pure)."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    return (
        WorkItem.needs_human.is_(True),
        or_(
            WorkItem.blocked_reason.is_(None),
            WorkItem.blocked_reason.not_like(f"{stale_decisions.GROUPED_REASON_LEAD}%"),
        ),
        WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
        WorkItem.correlation_key.like(f"{gate_keys.GATE_KEY_PREFIX}%"),
        WorkItem.correlation_key.like(f"%{case_id}"),
    )


async def _open_decisions(db: AsyncSession, case_id: uuid.UUID) -> list[Any]:
    """The decisions of :func:`_waits_on_its_card`, locked: the caller changes them."""
    from app.models.work_item import WorkItem

    rows = await db.execute(select(WorkItem).where(*_waits_on_its_card(case_id)).with_for_update())
    return list(rows.scalars())


#: The record detail :func:`_reason` appends, ``(record ..., source ..., status ...)``: a card never shows it (#4350).
_RECORD_DETAIL = re.compile(r"\s*\(record [^()]*\)")


def readable_reason(reason: str, evidence: str) -> str:
    """*reason* in words a person reads on a card (pure, #4350): the record detail left out.

    The record id, source and status stay in the case history note and in the decision's
    ``proposed_close`` payload; a reason still holding an id or a key falls back to *evidence*.
    """
    from app.services.decision_ask import unreadable_reasons

    words = _RECORD_DETAIL.sub("", reason or "").strip()
    return words if words and not unreadable_reasons(words) else evidence


def _option_unreadable(option: dict[str, Any]) -> bool:
    from app.services.decision_ask import unreadable_reasons

    return bool(unreadable_reasons(f"{option.get('label') or ''} {option.get('effect') or ''}"))


def close_option(*, evidence: str, reason: str, resolution: str) -> dict[str, str]:
    """The close option a proposed close adds to a decision (#4194): what the sweep concluded, in plain words.

    Words only (#4350): the evidence and the subject, never the record id the reason may name.
    """
    from app.services.decision_ask import MAX_EFFECT_CHARS, MAX_LABEL_CHARS

    label = f"Close: {evidence}"[:MAX_LABEL_CHARS]
    words = readable_reason(reason, evidence)
    effect = f"Resolves the case {resolution.replace('_', ' ')}, its other decisions cancelled. {words}"
    return {"key": PROPOSED_CLOSE_OPTION, "label": label, "effect": effect[:MAX_EFFECT_CHARS]}


def with_close_option(ask: Any, option: dict[str, str], *, recommend: bool = True) -> dict[str, Any] | None:
    """*ask* with the close *option* recommended, ``None`` when it already offers it readably (pure, #4194).

    A full ask (``decision_ask.MAX_OPTIONS``) gives up its last option for it: the person
    always sees the close the platform concluded. A close option already offered whose text
    a person cannot read (an id written before #4350) is replaced by *option* in place.

    With *recommend* false (#4371) the gate owner's recommendation stays: the close is one more
    option, and a full ask gives up its last option that is not the recommended one.
    """
    from app.services.decision_ask import MAX_OPTIONS

    if not isinstance(ask, dict) or not ask.get("question"):
        # A legacy decision with no structured ask keeps its card; the history note proposes the close.
        return None
    base = dict(ask)
    options = [o for o in base.get("options") or [] if isinstance(o, dict)]
    offered = [i for i, o in enumerate(options) if str(o.get("key", "")).casefold() == PROPOSED_CLOSE_OPTION]
    if offered:
        spoiled = [i for i in offered if _option_unreadable(options[i])]
        if not spoiled or _option_unreadable(option):
            return None
        for i in spoiled:
            options[i] = {**options[i], "label": option["label"], "effect": option["effect"]}
        base["options"] = options
        return base
    if not recommend:
        kept = str(base.get("recommendation") or "").casefold()
        while len(options) >= MAX_OPTIONS:
            spare = [i for i, o in enumerate(options) if str(o.get("key", "")).casefold() != kept]
            options.pop(spare[-1] if spare else len(options) - 1)
        base["options"] = [*options, option]
        return base
    options = [*options[: MAX_OPTIONS - 1], option]
    base["options"] = options
    base["recommendation"] = PROPOSED_CLOSE_OPTION
    return base


async def offer_close_on_decisions(
    db: AsyncSession, case: CtemCase, *, reason: str, evidence: str, resolution: str, recommend: bool = True
) -> int:
    """Add the proposed close, recommended, to every open decision of *case*; how many decisions changed (#4194).

    With *recommend* false (#4371) each decision keeps its own recommendation.

    Idempotent: a decision that already offers it is left as it is, so a second sweep adds
    nothing and a case proposed before the fix gets it at the next sweep. A grouped decision
    is offered it when it goes back to its own card.
    """
    from app.models.work_item import WorkItem
    from app.services.decision_ask import keep_composed_ask_readable

    option = close_option(evidence=evidence, reason=reason, resolution=resolution)

    def offering(current: Any) -> tuple[dict[str, Any], list[str]] | None:
        ask = with_close_option(current, option, recommend=recommend)
        if ask is None:
            return None
        # #4350: the card is checked before it is stored, as the create path does (#3262): a text
        # holding an id is dropped, never stored on a card a person reads.
        ask, dropped = keep_composed_ask_readable(ask, current)
        offered = any(
            isinstance(o, dict) and str(o.get("key", "")).casefold() == PROPOSED_CLOSE_OPTION
            for o in ask.get("options") or []
        )
        return (ask, dropped) if offered else None

    # #7486: read before any lock, so a case whose decisions offer the close already is read with its batch.
    asks = (await db.execute(select(WorkItem.ask).where(*_waits_on_its_card(case.id)))).scalars().all()
    if not any(offering(ask) for ask in asks):
        return 0
    changed = 0
    for item in await _open_decisions(db, case.id):
        if (offer := offering(item.ask)) is None:
            continue
        ask, dropped = offer
        for warning in dropped:
            logger.warning("CTEM case %s: proposed close kept readable: %s", case.id, warning)
        item.ask = ask
        item.payload = {
            **(item.payload or {}),
            PROPOSED_CLOSE_PAYLOAD: {"evidence": evidence, "reason": reason, "resolution": resolution},
        }
        changed += 1
    return changed


def repaired_close_ask(ask: Any, payload: Any) -> dict[str, Any] | None:
    """*ask* with its close option rewritten in words from the item's ``proposed_close`` payload (pure, #4350).

    ``None`` when the ask offers no close option a person cannot read, or the payload holds no
    proposed close: idempotent, a repaired card is never rewritten again.
    """
    proposed = (payload or {}).get(PROPOSED_CLOSE_PAYLOAD) if isinstance(payload, dict) else None
    if not isinstance(proposed, dict):
        return None
    evidence = str(proposed.get("evidence") or "")
    option = close_option(
        evidence=evidence,
        reason=str(proposed.get("reason") or evidence),
        resolution=str(proposed.get("resolution") or RESOLUTION),
    )
    return with_close_option(ask, option)


async def repair_close_cards(db: AsyncSession) -> list[str]:
    """Rewrite in words the close option of every open decision that offers it with an id (#4350); the item ids.

    The one-off repair of the cards spoiled before #4350, run with the readable-card pass of
    each build (:func:`app.services.work_item_ask_backfill.backfill_readable_asks`): no model,
    the option rebuilt from the item's own ``proposed_close`` payload. Idempotent: a repaired
    card is never read as spoiled again. Commits nothing.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    rows = await db.execute(
        select(WorkItem).where(
            WorkItem.needs_human.is_(True),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            WorkItem.correlation_key.like(f"{gate_keys.GATE_KEY_PREFIX}%"),
        )
    )
    repaired: list[str] = []
    for item in rows.scalars():
        ask = repaired_close_ask(item.ask, item.payload)
        if ask is None:
            continue
        item.ask = ask
        repaired.append(str(item.id))
    return repaired


async def propose_close(
    db: AsyncSession,
    case: CtemCase,
    *,
    reason: str,
    evidence: str,
    resolution: str,
    now: datetime,
    recommend: bool = True,
) -> bool:
    """The close a held gate decides (#3802, #4194): the history note once, the close option on every open decision.

    *recommend* false (#4371) leaves each decision's own recommendation in place.
    """
    noted = await _propose_close(db, case, reason=reason, evidence=evidence, now=now)
    offered = await offer_close_on_decisions(
        db, case, reason=reason, evidence=evidence, resolution=resolution, recommend=recommend
    )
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
    from app.services.work_item_ctem_case import case_id_of

    proposed = (item.payload or {}).get(PROPOSED_CLOSE_PAYLOAD)
    case_id = case_id_of(item.correlation_key, item.payload)
    if not isinstance(proposed, dict) or case_id is None:
        return False
    case = await open_cases.locked_case(db, case_id)
    if case is None or case.state not in OPEN_STATES:
        return False
    evidence = str(proposed.get("evidence") or "")[:300]
    reason = str(proposed.get("reason") or evidence)[:300]
    resolution = str(proposed.get("resolution") or same_upgrade.NOT_RELEVANT)
    who = answered_by or "a person"
    # The history names who accepted the close and on which decision.
    db.add(
        case_events.case_event(
            case.id,
            system_actor.SYSTEM_ACTOR,
            "note",
            now,
            reason=f"{CLOSE_ACCEPTED_LEAD}{who} on {item.correlation_key}"[:300],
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
            case_events.case_event(
                case.id,
                system_actor.SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{member.source}:{member.external_id}",
                evidence=evidence,
                reason=reason,
            )
        )
    db.add(
        case_history.transition(case, "resolved", now, reason=f"{reason} (accepted by {who})"[:300], evidence=evidence)
    )
    case.resolution_kind = resolution
    # This item is the answer: it ends done, never cancelled with the others.
    item.status = "done"
    item.completed_at = now
    item.result = PROPOSED_CLOSE_RESULT.format(case_id=case.id, resolution=resolution, evidence=evidence, who=who)
    await db.flush()
    await _cancel_decisions(db, case, evidence=evidence, subject=reason, now=now)
    if events is not None:
        events.add(
            case_topics.CASE_RESOLVED,
            pending_events.case_data(case),
            pending_events.event_id_of(case_topics.CASE_RESOLVED, case, f"proposed:{now.isoformat()}"),
        )
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)
    return True


def _reason(retirement: Retirement, subject: str, read_at: datetime | None = None) -> str:
    read = f", read {read_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}" if read_at else ""
    return f"{retirement.evidence}: {subject} ({retirement.detail()}{read})"[:300]


def _signal_subject(signal: Any) -> str:
    """What a closed member names: the repository of a code finding (#4330), else the subject."""
    if getattr(signal, "subject_kind", None) == CODE_SUBJECT:
        facts = signal.evidence if isinstance(signal.evidence, dict) else {}
        repository = str(facts.get("repository") or "").strip()
        label = str(signal.subject_ref or "").strip()
        return f"{label} in {repository}" if label and repository else repository or label
    return str(signal.subject_ref or "")


async def _close_members(
    db: AsyncSession,
    case: CtemCase,
    members: list[CtemCaseIssue],
    found: list[tuple[Retirement, str]],
    *,
    now: datetime,
    events: Any = None,
) -> None:
    """Close the retired members of a case that stays open (#4330): one ``issue_closed`` each, no resolution.

    A member close is not a resolution: it waits for no gate and the case's open decisions stay
    open. A first-measurement roll-up recounts the assets in its title.
    """
    for member, (retirement, member_subject) in zip(members, found, strict=True):
        member.open = False
        db.add(
            case_events.case_event(
                case.id,
                system_actor.SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{case_link.SIGNAL_SOURCE}:{member.external_id}",
                evidence=retirement.evidence,
                reason=_reason(retirement, member_subject, now),
            )
        )
    await db.flush()
    if first_measurement.is_first_measurement_case(case):
        await first_measurement.retitle_first_measurement(db, case)
    logger.info("CTEM case %s: %d retired member(s) closed, the case stays open", case.id, len(members))
    if events is not None:
        events.verticals.add(case.vertical)
        events.frame(case, "issue_closed", now)


async def close_retired_asset_cases(
    db: AsyncSession,
    *,
    events: Any = None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: sweep_round.PassRun | None = None,
) -> int:
    """Resolve the open cases whose every open member is a signal on an archived or removed asset.

    A case with other members still open closes its retired members one by one and stays open
    (#4330). A code finding is matched on the repository its evidence names. Heals the closes of
    the earlier activity-status rule first (:func:`reopen_misretired_cases`).
    Answers how many cases were resolved. The caller commits and publishes *events*
    (a ``pending_events.PendingEvents``). With *deadline* (a ``time.monotonic()`` value, #4094) the
    pass stops before the next inventory read or case past it; what it did not reach waits for the
    next sweep. The candidates are read in case order, PASS_BATCH at a time, each batch after the
    last case read (#4335), so a pass reaches every member its deadline leaves time for. *run* (#6914)
    says after which case to start and is told where the pass stopped.
    """
    now = now or datetime.now(UTC)
    run = run or sweep_round.PassRun()
    if run.after is None:
        await reopen_misretired_cases(db, events=events, now=now)
    resolved = 0
    # #4335: read the candidates in order and go on after the last case read, so the members past the
    # first PASS_BATCH are reached in the same pass instead of never.
    more = True
    while more:
        signals, more = await sweep_round.whole_cases(db, _candidates(run.after), CtemSignal.case_id, PASS_BATCH)
        if not signals:
            break
        resolved += await _close_batch(db, signals, events=events, now=now, deadline=deadline, run=run)
        if run.cut:
            logger.info(
                "CTEM retired close: the sweep reached its deadline; %d case(s) left wait for the next sweep",
                await sweep_round.cases_left(db, _candidates(run.after), CtemSignal.case_id),
            )
            break
        run.after = signals[-1].case_id
    if resolved:
        await db.flush()
    return resolved


def _candidates(after: uuid.UUID | None) -> Select[tuple[CtemSignal]]:
    """The open asset and code members of the open cases after *after*, in case order."""
    query = (
        select(CtemSignal)
        .join(CtemCase, CtemCase.id == CtemSignal.case_id)
        .join(
            CtemCaseIssue,
            (CtemCaseIssue.case_id == CtemSignal.case_id)
            & (CtemSignal.id == member_signal.member_signal_id())
            & CtemCaseIssue.open.is_(True),
        )
        .where(
            CtemCase.state.in_(OPEN_STATES),
            CtemCase.demo.is_(False),
            CtemSignal.subject_kind.in_((ASSET_SUBJECT, CODE_SUBJECT)),
        )
    )
    if after is not None:
        query = query.where(CtemSignal.case_id > after)
    return query.order_by(CtemSignal.case_id, CtemSignal.id)


async def _close_batch(
    db: AsyncSession, signals: list[CtemSignal], *, events: Any, now: datetime, deadline: float | None, run: PassRun
) -> int:
    """Close what one candidate batch shows retired; answers how many cases were resolved.

    Cut while the inventories are read, the cases before the first one not read are settled. Once an inventory is
    read, one case is settled whatever the deadline, so a slow read never holds *run* where it is (#6914).
    """
    by_org: dict[uuid.UUID, list[CtemSignal]] = {}
    for signal in signals:
        by_org.setdefault(signal.organization_id, []).append(signal)
    retired_signal: dict[str, tuple[Retirement, str]] = {}
    read: set[uuid.UUID] = set()
    for organization_id, rows in by_org.items():
        if ctem_deadline.past_deadline(deadline):
            break
        read.add(organization_id)
        keys = {str(s.id): signal_key(s.subject_kind, s.subject_ref, s.evidence) for s in rows}
        retired = await _retired(db, organization_id, list(dict.fromkeys(k for k in keys.values() if k)))
        for signal in rows:
            hit = retired.get(keys[str(signal.id)])
            if hit:
                retired_signal[str(signal.id)] = (hit, _signal_subject(signal))
    found_in = {s.case_id for s in signals if str(s.id) in retired_signal}
    of_case: dict[uuid.UUID, list[CtemSignal]] = {}
    for signal in signals:
        if signal.case_id and signal.organization_id in read:
            of_case.setdefault(signal.case_id, []).append(signal)
    waiting = [case_id for case_id in of_case if case_id in found_in]
    idle: dict[uuid.UUID, bool] = {}

    def settling(case_id: uuid.UUID) -> batched_reads.Work:
        return lambda reads: _settle_retired(
            reads, case_id, of_case[case_id], retired_signal, events=None, now=now, read_case=_case_as_read
        )

    resolved = settled = 0
    for case_id, organization_id in dict.fromkeys((s.case_id, s.organization_id) for s in signals if s.case_id):
        if organization_id not in read or (settled and case_id in found_in and ctem_deadline.past_deadline(deadline)):
            run.cut = True
            break
        run.after = case_id
        if case_id not in found_in:
            continue
        settled += 1
        if case_id not in idle:
            ahead = await batched_reads.next_batch(db, waiting[waiting.index(case_id) :])
            answers = await batched_reads.idle(db, [settling(i) for i in ahead], deadline=deadline)
            idle |= dict(zip(ahead, answers, strict=True))
        if idle[case_id]:
            continue
        resolved += await _settle_retired(
            db, case_id, of_case[case_id], retired_signal, events=events, now=now, read_case=open_cases.locked_case
        )
    return resolved


async def _case_as_read(db: AsyncSession, case_id: uuid.UUID) -> CtemCase | None:
    """The case, not locked: for a decision that writes nothing (#7486)."""
    return await db.get(CtemCase, case_id)


async def _settle_retired(
    db: AsyncSession,
    case_id: uuid.UUID,
    signals: list[CtemSignal],
    retired_signal: Mapping[str, tuple[Retirement, str]],
    *,
    events: Any,
    now: datetime,
    read_case: Callable[[AsyncSession, uuid.UUID], Awaitable[CtemCase | None]],
) -> bool:
    """Close, or propose to close, what *retired_signal* shows retired on a case; whether the case is resolved.

    *signals* are the signals of the case. A case that waits for a person has nothing new to write at most sweeps, so
    the cases are first decided on reads sent together (#7486), then on their own, locked, when there is something.
    """
    members = list(
        (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))))
        .scalars()
        .all()
    )
    retired_members = [m for m in members if m.source == case_link.SIGNAL_SOURCE and m.external_id in retired_signal]
    if not retired_members:
        return False
    case = await read_case(db, case_id)
    if case is None or case.state not in OPEN_STATES:
        return False
    chosen = {str(s.id) for s in signals if s.case_id == case_id and person_choice.opened_by_person(s)}
    if len(retired_members) < len(members):
        # #7337: a member a person opened the case on is not closed on its asset's state.
        retired_members = [m for m in retired_members if m.external_id not in chosen]
        if not retired_members:
            return False
        # #4330: other members stay open (another repository of a multi-asset case): close the
        # retired ones one by one; the case and its decisions stay as they are.
        found = [retired_signal[m.external_id] for m in retired_members]
        await _close_members(db, case, retired_members, found, now=now, events=events)
        return False
    if await _preconditions_owed(db, case.id):
        # #2947: an archive chosen on an option with owner preconditions (no secrets left, ...) is
        # not proof of resolution: the archive state alone never closes it, a person does.
        logger.info("CTEM case %s kept open: its remediation option has preconditions", case.id)
        return False
    found = [retired_signal[m.external_id] for m in members]
    evidence = REMOVED if all(r.evidence == REMOVED for r, _ in found) else close_reasons.ARCHIVED
    subject = ", ".join(dict.fromkeys(s for _, s in found))
    reason = _reason(found[0][0], subject) if len(found) == 1 else f"{evidence}: {subject}"[:300]
    held = await _gate_holds(db, case)
    silent = {str(s.id) for s in signals if s.trigger_path == "stale_asset"}
    # #7459: a case that asks to decommission an asset nobody sees has its answer once the inventory removed it.
    answered = all(
        r.evidence == close_reasons.ARCHIVED or (r.unseen and m.external_id in silent)
        for m, (r, _) in zip(members, found, strict=True)
    )
    # #7337: a case a person opened is never closed on its asset's state, only proposed.
    if chosen or (held and not answered):
        # #3802: a gate that waits for a person is never bypassed on a removal inferred from the change
        # log: the close is proposed, the person decides. A lifecycle tag the code host or the source
        # wrote (archived, decommissioned, retired) is the source's own fact and resolves through the
        # held gate (#4381, the #4330 ruling).
        if await propose_close(db, case, reason=reason, evidence=evidence, resolution=RESOLUTION, now=now):
            logger.info("CTEM case %s: close proposed to its gate (%s)", case.id, reason)
        return False
    for member, (retirement, member_subject) in zip(members, found, strict=True):
        member.open = False
        db.add(
            case_events.case_event(
                case.id,
                system_actor.SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{case_link.SIGNAL_SOURCE}:{member.external_id}",
                evidence=retirement.evidence,
                reason=_reason(retirement, member_subject),
            )
        )
    db.add(case_history.transition(case, "resolved", now, reason=reason, evidence=evidence))
    case.resolution_kind = RESOLUTION
    cancelled = await _cancel_decisions(
        db,
        case,
        evidence=(
            f"{evidence}, read {now.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}, "
            f"{UNSEEN_CLOSE if evidence == REMOVED else SOURCE_CLOSE}"
            if held
            else evidence
        ),
        subject=reason if held else subject,
        now=now,
    )
    logger.info("CTEM case %s resolved: %s, %d decision(s) cancelled", case.id, reason, cancelled)
    if events is not None:
        events.add(
            case_topics.CASE_RESOLVED,
            pending_events.case_data(case),
            pending_events.event_id_of(case_topics.CASE_RESOLVED, case, f"retired:{now.isoformat()}"),
        )
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)
    return True


def _signal_id(issue: str | None) -> uuid.UUID | None:
    prefix = "signal:"
    if not issue or not issue.startswith(prefix):
        return None
    try:
        return uuid.UUID(issue[len(prefix) :])
    except ValueError:
        return None


async def _with_a_wrong_close(db: AsyncSession, ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """The cases of *ids* :func:`_wrong_close` may find wrong, read a batch at a time (#7486).

    A case rightly closed stays among them for good, so read one by one they would cost their reads at every sweep.
    """

    async def right(reads: AsyncSession, case_id: uuid.UUID) -> None:
        if await _wrong_close(reads, case_id) is not None:
            raise batched_reads.NotReadOnlyError

    wrong: list[uuid.UUID] = []
    for start in range(0, len(ids), batched_reads.CASES):
        batch = ids[start : start + batched_reads.CASES]
        answers = await batched_reads.idle(db, [partial(right, case_id=i) for i in batch])
        wrong += [case_id for case_id, stands in zip(batch, answers, strict=True) if not stands]
    return wrong


async def _wrong_close(db: AsyncSession, case_id: uuid.UUID) -> tuple[CtemCaseEvent, list[CtemSignal]] | None:
    """The last state event of a case closed ``asset archived`` and its closed signals, ``None`` when the close stands."""
    last = (
        await db.execute(
            select(CtemCaseEvent)
            .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "state")
            .order_by(CtemCaseEvent.at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if last is None or last.to_value != "resolved" or last.evidence != close_reasons.ARCHIVED:
        return None
    closed = {
        sid
        for (issue,) in (
            await db.execute(
                select(CtemCaseEvent.issue).where(
                    CtemCaseEvent.case_id == case_id,
                    CtemCaseEvent.kind == "issue_closed",
                    CtemCaseEvent.evidence == close_reasons.ARCHIVED,
                )
            )
        ).all()
        if (sid := _signal_id(issue)) is not None
    }
    if not closed:
        return None
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.id.in_(closed)))).scalars().all())
    if not signals:
        return None
    keys = {s.id: signal_key(s.subject_kind, s.subject_ref, s.evidence) for s in signals}
    retired = await _retired(db, signals[0].organization_id, list(dict.fromkeys(k for k in keys.values() if k)))
    return (last, signals) if any(keys[s.id] not in retired for s in signals) else None


async def reopen_misretired_cases(db: AsyncSession, *, events: Any = None, now: datetime | None = None) -> int:
    """Reopen the cases the platform resolved ``asset archived`` without a lifecycle fact (#3802); how many.

    A case whose last state event is that system resolve, and one of whose closed members names
    a subject the inventory does not retire under the lifecycle rule (an activity status only),
    reopens to :func:`ctem_case_status.reopen_target` with those members. A case closed since by
    anything else, or whose asset is archived indeed, stays closed. The decision items the close
    cancelled are not refiled: the reopen raises ``ctem_case.reopened`` and the owning loop runs.
    """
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
                    CtemCaseEvent.evidence == close_reasons.ARCHIVED,
                    CtemCaseEvent.actor == system_actor.SYSTEM_ACTOR,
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
    for case_id in await _with_a_wrong_close(db, ids):
        found = await _wrong_close(db, case_id)
        if found is None:
            continue
        last, signals = found
        case = await open_cases.locked_case(db, case_id)
        if case is None or case.state != "resolved":
            continue
        target = case_status.reopen_target(case)
        db.add(case_history.transition(case, target, now, reason=HEAL_REASON, keeps_proof=True))
        case.resolution_kind = None
        wanted = {str(s.id) for s in signals}
        members = (
            (
                await db.execute(
                    select(CtemCaseIssue).where(
                        CtemCaseIssue.case_id == case_id,
                        CtemCaseIssue.source == case_link.SIGNAL_SOURCE,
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
                case_events.case_event(
                    case.id,
                    system_actor.SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{case_link.SIGNAL_SOURCE}:{member.external_id}",
                    reason=HEAL_REASON[:300],
                )
            )
        reopened += 1
        logger.info("CTEM case %s reopened: %s", case.id, HEAL_REASON)
        if events is not None:
            events.add(
                case_topics.CASE_REOPENED,
                pending_events.case_data(case),
                pending_events.event_id_of(case_topics.CASE_REOPENED, case, f"heal:{last.id}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if reopened:
        await db.flush()
    return reopened


__all__ = [
    "ACTIVITY_STATUSES",
    "CODE_SUBJECT",
    "LIFECYCLE_TAGS",
    "REMOVED",
    "RESOLUTION",
    "RecordRead",
    "Retirement",
    "close_retired_asset_cases",
    "owned_retired_of",
    "owning_repository",
    "readable_reason",
    "reopen_misretired_cases",
    "repair_close_cards",
    "repaired_close_ask",
    "retired_of",
    "signal_key",
    "subject_key",
]
