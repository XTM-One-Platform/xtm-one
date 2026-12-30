# SPDX-License-Identifier: Apache-2.0

"""Delete CTEM cases, one or many, administrators only (#1723).

A delete removes the case and everything tied to it, so its fix key is free and
the next case for that key opens fresh, with no old history:

- its members and history (``ctem_case_issues``, ``ctem_case_events``: ``ON DELETE CASCADE``);
- its open work items (gates, loop steps, fleet case items, re-tests): every
  non-terminal item whose correlation key names the case id is cancelled with
  a result that says why;
- its armed timers (loop reminders, gate and loop watches): every armed timer
  whose correlation key names the case id is cancelled;
- its signals: a signal that opened or joined the case goes back to the scope
  gate (state ``new``, decision cleared, decided again), so the scheduled case
  sweep regroups it on its fix key.

A case UUID names one case only, so a correlation key that holds it belongs to
that case whatever the fleet or step that wrote it: no key list to keep in step.
An item or timer whose key cannot hold the case id (a fleet keyed by its own
objects, the OpenAEV detection desk's ``gap``, ``retest`` and ``launch``
items) belongs to the case through its payload (#2389): ``ctem_case_id``
names the case, or ``simulation_id`` names a simulation the case records (a
validation reference or an attack-path hop), for an item filed before the
writer set the case link.

One audit row per case (who, when, reason, and the case summary, kept in the
audit row since the case is gone). ``dry_run`` answers the same summary and
writes nothing. The summary names the case's threat package: its OpenCTI draft
or Grouping lives outside XTM One and is not removed by the delete (#2328). Its
security coverage is turned off (``auto_enrichment_disable`` true, in the
package's draft while the package is drafted) with the administrator's own
OpenCTI access, so the validation module never builds a scenario for a case
that no longer exists; the summary and the audit row say what was done, and a
dry run names it and calls nothing (#2397). A
case read on the id of a deleted case answers that it was deleted, from the
audit row (:func:`deleted_case_answer`), never a bare "No case".

The source issues of a case built by a recompute (OpenCTI,
OpenAEV) are not recreated by a recompute alone: recompute never builds a case
(#1529); they come back through their signals and the gate.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.opencti import package_reads
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem.cases import case_facts, decision_group_cards
from app.services.ctem.cases import threat_package as ctem_threat_package
from app.services.ctem.core import product_credentials
from app.services.ctem.scoping import scope_gate_store as gate_store
from app.services.ctem.scoping import stale_decisions
from app.services.ctem.signals import case_link

logger = logging.getLogger(__name__)

#: Most cases one delete names or one filter selects.
MAX_CASES = 200
#: The ``opened_by`` filter value of a case built by a source read before signals.
OPENED_BY_LEGACY = "legacy"
#: The result written on a work item a case delete cancelled.
CANCELLED_ITEM_RESULT = "Cancelled: CTEM case {case_id} was deleted by an administrator ({actor}). {reason}"
#: The outcome written on a timer a case delete cancelled.
CANCELLED_TIMER_OUTCOME = "cancelled: CTEM case {case_id} deleted"
#: Payload field naming the CTEM case an item or timer belongs to when its key cannot (#2389).
CASE_LINK_FIELD = "ctem_case_id"
#: Payload field naming the simulation an item was derived from; matched on the case's simulations (#2389).
SIMULATION_LINK_FIELD = "simulation_id"
#: What the summary says about a threat package the delete leaves in OpenCTI (#2328).
PACKAGE_LEFT = (
    "The delete does not remove this threat package from OpenCTI: discard its draft or Grouping there, "
    "or reuse it for the next case on the same fix."
)
#: The outcome of a coverage the delete turned off (#2397).
COVERAGE_DISABLED = "auto enrichment turned off: the validation module builds no scenario from it"
#: The outcome a dry run names for a coverage (#2397).
COVERAGE_WOULD_DISABLE = "would turn auto enrichment off; nothing was called"
#: How many levels of ``blocked_on`` a case's work follows (#4202): an advisory on a gate release on a gate item is 2.
WAITING_DEPTH = 3
#: Most blocker ids one ``blocked_on`` read names (#4202).
WAITING_BATCH = 200


def origin(events: Iterable[Any]) -> str:
    """How a case came to be, from its history: ``signal``, ``split`` or ``legacy``.

    The same reading as the Cases page (``case-loop-reason.ts`` ``noSignalOrigin``):
    a case split by a person or an agent has a ``created`` event to ``manual``; a
    case a signal opened or joined names it (one it only held did neither, #6729);
    a case with neither was built by a source read before the readers recorded signals.
    """
    rows = list(events)
    if any(getattr(e, "kind", None) == "created" and getattr(e, "to_value", None) == "manual" for e in rows):
        return "split"
    for e in rows:
        opened = getattr(e, "kind", None) == "created" and (getattr(e, "reason", None) or "").startswith("signal ")
        if opened or case_link.signal_joined(e):
            return "signal"
    return OPENED_BY_LEGACY


@dataclass
class CaseDeletion:
    """What one case delete removes (also the dry-run answer)."""

    id: str
    title: str
    state: str
    keys: list[str]
    opened_by: str
    severity: str | None
    created_at: str | None
    members: int
    events: int
    work_items: list[str] = field(default_factory=list)
    timers: list[str] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    threat_package: dict[str, Any] | None = None
    coverage: dict[str, Any] | None = None

    def summary(self) -> dict[str, Any]:
        package = {**self.threat_package, "left_in_opencti": PACKAGE_LEFT} if self.threat_package else None
        if package is not None and self.coverage is not None:
            package["coverage"] = self.coverage
        return {
            "id": self.id,
            "title": self.title,
            "state": self.state,
            "keys": self.keys,
            "opened_by": self.opened_by,
            "severity": self.severity,
            "created_at": self.created_at,
            "members": self.members,
            "events": self.events,
            "work_items": self.work_items,
            "timers": self.timers,
            "signals": self.signals,
            "threat_package": package,
        }


async def select_cases(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    case_ids: Iterable[uuid.UUID] = (),
    states: Iterable[str] = (),
    opened_by: str | None = None,
    vertical: str | None = None,
) -> tuple[list[CtemCase], list[str]]:
    """The cases a delete names (ids) or selects (a filter); ``(cases, unknown ids)``.

    Ids and a filter combine: a named case must also match the filter. At most
    :data:`MAX_CASES` cases are answered (the oldest first).
    """
    query = select(CtemCase).where(CtemCase.organization_id == organization_id)
    wanted = list(dict.fromkeys(case_ids))
    if wanted:
        query = query.where(CtemCase.id.in_(wanted))
    state_list = [s for s in states if s]
    if state_list:
        query = query.where(CtemCase.state.in_(state_list))
    if vertical:
        query = query.where(CtemCase.vertical == vertical)
    cases = list((await db.execute(query.order_by(CtemCase.created_at.asc()))).scalars())
    if opened_by:
        history = await _events(db, [c.id for c in cases])
        cases = [c for c in cases if origin(history.get(c.id, [])) == opened_by]
    found = {c.id for c in cases}
    unknown = [str(cid) for cid in wanted if cid not in found]
    return cases[:MAX_CASES], unknown


async def _events(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CtemCaseEvent]]:
    out: dict[uuid.UUID, list[CtemCaseEvent]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    for row in (await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id.in_(case_ids)))).scalars():
        out.setdefault(row.case_id, []).append(row)
    return out


#: The providers whose validation references name a simulation (#4802).
SIMULATION_PROVIDERS = frozenset({"openaev"})
#: An entry field that names its simulation explicitly, whatever the entry's provider or kind (#4802).
SIMULATION_FIELD = "simulation"
#: Validation kinds that read an inventory or a source, never a simulation (#4802).
NON_SIMULATION_KINDS = frozenset(
    {"inventory", "rescan", "agent_status", "agent-status", "first_measurement", "source", "scanner"}
)
#: Evidence types of a passive read or a version inventory (#4802); an active entry of these types
#: is the verdict of the simulation it ran and still names it (#5026).
NON_SIMULATION_EVIDENCE = frozenset({"exposure", "remediation"})


def _asset_source_ids(entry: dict[str, Any]) -> set[str]:
    """The module ids of the assets an entry attached (``assets[].source_ids[].external_id``)."""
    found: set[str] = set()
    for asset in entry.get("assets") or ():
        if not isinstance(asset, dict):
            continue
        for pair in asset.get("source_ids") or ():
            if isinstance(pair, dict) and pair.get("external_id"):
                found.add(str(pair["external_id"]).strip())
    return found


def simulation_of(entry: Any) -> str | None:
    """The simulation a validation *entry* names, ``None`` for an asset or inventory read (#4802).

    An explicit ``simulation`` field wins. Else the ``ref`` of an OpenAEV entry whose kind is not
    an inventory or source read, whose evidence is not an exposure or remediation read (unless the
    entry is ``source_mode: active``: a simulation verdict labelled as exposure proof, #5026), that is not
    a ``scheme:id`` reference and is not the module id of an asset the entry itself attached: an
    agent-status read records the OpenAEV asset id as its ref, and that id is shared by every case
    on the asset, so it never ties a work item to one case.
    """
    if not isinstance(entry, dict):
        return None
    explicit = str(entry.get(SIMULATION_FIELD) or "").strip()
    if explicit:
        return explicit
    if str(entry.get("provider") or "").strip().lower() not in SIMULATION_PROVIDERS:
        return None
    if str(entry.get("kind") or "").strip().lower() in NON_SIMULATION_KINDS:
        return None
    active = str(entry.get("source_mode") or "").strip().lower() == "active"
    if not active and str(entry.get("evidence_type") or "").strip().lower() in NON_SIMULATION_EVIDENCE:
        return None
    # A passive read (an agent status, an inventory) or a version read runs no simulation.
    if str(entry.get("source_mode") or "").strip().lower() == "passive" or entry.get("running_versions"):
        return None
    ref = str(entry.get("ref") or "").strip()
    if not ref or ":" in ref or ref in _asset_source_ids(entry):
        return None
    return ref


def case_simulations(case: Any) -> list[str]:
    """The simulation ids *case* records: its simulation validations and its attack-path hops (#2389, #4802).

    A validation reference counts only when it names a simulation (:func:`simulation_of`): an
    asset id, an inventory read or another provider's reference is never one.
    """
    entries = [e for e in getattr(case, "validations", None) or [] if isinstance(e, dict)]
    # An asset any entry attached is never a simulation, whichever entry names it as its ref.
    assets = set().union(*(_asset_source_ids(e) for e in entries)) if entries else set()
    found: list[str] = []
    for entry in entries:
        ref = simulation_of(entry)
        if ref and ref not in assets:
            found.append(ref)
    path = getattr(case, "attack_path", None) or {}
    for hop in (path.get("hops") or []) if isinstance(path, dict) else []:
        sim = str((hop or {}).get("simulation") or "").strip() if isinstance(hop, dict) else ""
        if sim:
            found.append(sim)
    return list(dict.fromkeys(found))


def _uuid_like(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


#: A ``ctem:`` key whose last segment is a case id (``work_item_ctem_case.case_id_of``), as a regex.
CASE_KEY_PATTERN = r"^ctem:.+:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
#: The payload field ``work_item_ctem_case.case_id_of`` reads first.
PAYLOAD_CASE_FIELD = "case_id"


def _names_another_case(column: Any, payload: Any, case_id: str) -> Any:
    """SQL: the row's key or payload names a case other than *case_id* (#4802).

    A ``ctem:<...>:<case id>`` key, a payload ``ctem_case_id`` or ``case_id``: each says whose
    work the row is, so it is never matched to another case by a simulation or a free-text hit.
    NULL-safe: a row that names no case answers false.
    """
    from sqlalchemy import and_

    linked = payload[CASE_LINK_FIELD].as_string()
    named = payload[PAYLOAD_CASE_FIELD].as_string()
    return or_(
        and_(linked.is_not(None), linked != "", linked != case_id),
        and_(named.is_not(None), named != "", named != case_id),
        and_(column.is_not(None), column.regexp_match(CASE_KEY_PATTERN), ~column.contains(case_id)),
    )


def _belongs_to(column: Any, payload: Any, case: Any, *, text_column: Any = None) -> Any:
    """The rows of *case*: its id in the key, its id in the payload case link, or one of its simulations.

    A simulation matches the payload ``simulation_id``; on a work item filed before
    any link field existed, a simulation UUID written in its description matches too.
    Both indirect paths skip a row whose key or payload names another case (#4802):
    an item that says whose work it is is never another case's work, whatever UUID
    its text or its payload shares with this case.
    """
    from sqlalchemy import and_

    case_id = str(case.id)
    clauses = [column.contains(case_id), payload[CASE_LINK_FIELD].as_string() == case_id]
    # A demo case copies its source's validations (#3475): their simulations name the source's
    # items, so a demo case owns only the rows that name its own id.
    simulations = [] if getattr(case, "demo", False) else case_simulations(case)
    if simulations:
        indirect = [payload[SIMULATION_LINK_FIELD].as_string().in_(simulations)]
        if text_column is not None:
            indirect.extend(text_column.contains(sim) for sim in simulations if _uuid_like(sim))
        clauses.append(and_(or_(*indirect), ~_names_another_case(column, payload, case_id)))
    return or_(*clauses)


async def _open_items(db: AsyncSession, case: Any, *, lock: bool = False) -> list[Any]:
    """The open work items of *case*; *lock*: read under ``FOR UPDATE``, fresh from the committed rows (#3560).

    The cleanup of an earlier close decides on each item's filing time: a requeue committed
    after the sweep first read the item must be seen, never a stale copy the session holds.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    query = select(WorkItem).where(
        _belongs_to(WorkItem.correlation_key, WorkItem.payload, case, text_column=WorkItem.description),
        WorkItem.status.notin_(WORK_ITEM_TERMINAL_STATUSES),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    own = list((await db.execute(query)).scalars())
    return own + await _waiting_items(db, own, lock=lock)


async def _waiting_on(db: AsyncSession, blocker_ids: list[str], *, lock: bool = False) -> list[Any]:
    """The open work items whose ``blocked_on`` names one of *blocker_ids* (#4202)."""
    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB

    from app.core.json_sql import when_json_parseable
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    found: list[Any] = []
    for start in range(0, len(blocker_ids), WAITING_BATCH):
        chunk = blocker_ids[start : start + WAITING_BATCH]
        query = select(WorkItem).where(
            WorkItem.blocked_on.is_not(None),
            or_(
                *(
                    when_json_parseable(WorkItem.blocked_on, cast(WorkItem.blocked_on, JSONB).contains([blocker]))
                    for blocker in chunk
                )
            ),
            WorkItem.status.notin_(WORK_ITEM_TERMINAL_STATUSES),
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        found.extend((await db.execute(query)).scalars())
    return found


def _only_waits_on(row: Any, ids: set[str]) -> bool:
    """Whether every id in *row*'s ``blocked_on`` is one of *ids* (#4202)."""
    blockers = {str(b) for b in getattr(row, "blocked_on", None) or [] if b}
    return bool(blockers) and blockers <= ids


async def _waiting_items(db: AsyncSession, items: list[Any], *, lock: bool = False) -> list[Any]:
    """The open items that wait on *items* through ``blocked_on``, up to :data:`WAITING_DEPTH` levels (#4202).

    An item keyed on another object (a fleet health ``past_due`` card keyed on the case's loop
    item, a gate-release item keyed on the gate) names no case, yet it exists only for the
    case's own item it waits on. A case's work is its own items and the items that wait on
    them: cancelled together, the waiting item is never reopened by the ``blocked_on``
    release of a blocker the close cancelled. An item that waits on another case's item,
    or on any item outside the case's work besides one of the case's, is never reached:
    it still waits on something alive and its own release decides.
    """
    seen = {str(i.id) for i in items}
    frontier = sorted(seen)
    found: list[Any] = []
    for _ in range(WAITING_DEPTH):
        if not frontier:
            break
        level = [row for row in await _waiting_on(db, frontier, lock=lock) if str(row.id) not in seen]
        level = [row for row in {str(row.id): row for row in level}.values() if _only_waits_on(row, seen)]
        seen.update(str(row.id) for row in level)
        found.extend(level)
        frontier = [str(row.id) for row in level]
    return found


def filed_at(created: Any, payload: Any) -> datetime | None:
    """When a row was last filed: its creation, or the later requeue its payload stamps (#3560).

    An item put back in the queue on a closed case is new work from that moment, so a
    cleanup bounded by the close leaves it alone. ``None`` when no time is known.
    """
    from app.services.work_item import REQUEUED_AT_FIELD

    times: list[datetime] = []
    if isinstance(created, datetime):
        times.append(created if created.tzinfo is not None else created.replace(tzinfo=UTC))
    stamp = payload.get(REQUEUED_AT_FIELD) if isinstance(payload, dict) else None
    if isinstance(stamp, str):
        try:
            requeued = datetime.fromisoformat(stamp)
        except ValueError:
            requeued = None
        if requeued is not None:
            times.append(requeued if requeued.tzinfo is not None else requeued.replace(tzinfo=UTC))
    return max(times) if times else None


def _filed_by(row: Any, filed_before: datetime | None) -> bool:
    """Whether *row* was filed (created or requeued) at or before *filed_before* (always, with no bound or no time)."""
    filed = filed_at(getattr(row, "created_at", None), getattr(row, "payload", None))
    if filed_before is None or filed is None:
        return True
    bound = filed_before if filed_before.tzinfo is not None else filed_before.replace(tzinfo=UTC)
    return filed <= bound


async def _flow_held_ids(db: AsyncSession, items: list[Any]) -> set[str]:
    """The ids of the held *items* no run is named on that an active flow run works on (#3560)."""
    from app.models.flow_run import FLOW_RUN_ACTIVE_STATUSES, FlowRun

    ids = [str(i.id) for i in items if i.status in ("claimed", "in_progress") and i.claimed_by_run_id is None]
    if not ids:
        return set()
    work_item_id = FlowRun.trigger_context["work_item_id"].astext
    rows = await db.execute(
        select(work_item_id).where(FlowRun.status.in_(FLOW_RUN_ACTIVE_STATUSES), work_item_id.in_(ids))
    )
    return {str(row[0]) for row in rows.all()}


async def _armed_timers(db: AsyncSession, case: Any) -> list[Any]:
    from app.models.platform_timer import TIMER_ARMED, PlatformTimer

    return list(
        (
            await db.execute(
                select(PlatformTimer).where(
                    _belongs_to(PlatformTimer.correlation_key, PlatformTimer.payload, case),
                    PlatformTimer.state == TIMER_ARMED,
                )
            )
        ).scalars()
    )


async def hand_timers(
    db: AsyncSession, case: Any, survivor_id: uuid.UUID
) -> tuple[list[Any], list[tuple[datetime, datetime]]]:
    """Re-point the armed timers of a merged-away *case* to the survivor (#7319); the timers moved, then the dates left.

    One the survivor already has under the same key stays with *case*, whose merge cancels it: its due date is
    answered with the due date of the survivor's own, soonest first, so the merge can say it.
    """
    from app.models.platform_timer import TIMER_ARMED, PlatformTimer

    old, new = str(case.id), str(survivor_id)
    timers = await _armed_timers(db, case)
    keys = {t.id: t.correlation_key.replace(old, new) for t in timers}
    rows = await db.execute(
        select(PlatformTimer.agent_id, PlatformTimer.correlation_key, PlatformTimer.due_at).where(
            PlatformTimer.state == TIMER_ARMED,
            PlatformTimer.correlation_key.in_(sorted(set(keys.values()))),
            PlatformTimer.id.not_in(list(keys)),
        )
    )
    taken = {(agent, key): due_at for agent, key, due_at in rows.all()}
    moved = [t for t in timers if (t.agent_id, keys[t.id]) not in taken]
    left = sorted((t.due_at, taken[t.agent_id, keys[t.id]]) for t in timers if (t.agent_id, keys[t.id]) in taken)
    for timer in moved:
        timer.correlation_key = keys[timer.id]
        timer.payload = json.loads(json.dumps(timer.payload or {}).replace(old, new))
    await db.flush()
    return moved, left


async def _record_decisions(db: AsyncSession, items: list[Any]) -> None:
    """The ROI record of each case loop item a close cancelled (#3251), best effort."""
    from app.services.roi_records import ctem_case_id_of, record_work_item_units

    for item in items:
        owner = getattr(item, "owner_agent_id", None)
        key = getattr(item, "correlation_key", None)
        if owner is None or ctem_case_id_of(key) is None:
            continue
        await record_work_item_units(
            db,
            work_item_id=item.id,
            agent_id=owner,
            correlation_key=key,
            cancelled_by_close=True,
        )


async def _cancel_past_due_cards(db: AsyncSession, items: list[Any], result: str, *, now: datetime) -> list[Any]:
    """Cancel the open fleet health ``past_due`` cards about the cancelled *items* (#4383); their ids.

    A card filed as a plain decision (no ``blocked_on``) is not reached by the
    :func:`_waiting_items` walk, and this bulk write never goes through the work item
    service that supersedes the cards of an item it ends. Same session, same result as
    the items; a card in hand (answered, or claimed by a run) is left to its run; the
    cards' status events are raised once the caller commits.
    """
    if not items:
        return []
    from app.services.fleet_health_cards import cancel_past_due_cards_about, publish_after_commit

    previous = await cancel_past_due_cards_about(db, [i.id for i in items], result, now=now, skip=[i.id for i in items])
    publish_after_commit(db, previous)
    return list(previous)


#: The payload list naming every CTEM case a PIR desk draft card serves (#5627); ``ctem_case_id`` names the first.
CASE_LIST_FIELD = "ctem_case_ids"
#: The payload field a PIR desk draft card names the PIR standing case it also serves by (#5660).
STANDING_CASE_FIELD = "standing_case_id"
#: The payload list of the cases that closed while a kept PIR desk draft card served them (#5660).
CLOSED_CASES_FIELD = "closed_ctem_case_ids"
#: Who the platform's discard answer on a PIR desk draft card names (#5660).
DRAFT_DISCARD_BY = "the platform"
#: The discard option a draft card's ask is read for, by key or label (``opencti_pir_desk._DRAFT_APPROVAL``).
DRAFT_DISCARD_OPTION = "discard"
#: The text of the platform's discard answer on a draft card whose only case ended (#5660).
DRAFT_DISCARD_TEXT = (
    "CTEM case {case_id} was {ended} and this draft served no other case: discard it "
    "(the PIR desk's discard path applies)."
)
#: The note on a draft card kept open for the other cases it serves (#5660).
DRAFT_KEPT_NOTE = (
    "CTEM case {case_id} was {ended}: its content in this draft is flagged for removal; the card stays "
    "open for {others}."
)


def _served_cases(payload: object) -> list[str]:
    """The CTEM case ids a PIR desk card's payload names, ``ctem_case_ids`` then ``ctem_case_id``, lower case, once each."""
    if not isinstance(payload, dict):
        return []
    named: list[object] = []
    listed = payload.get(CASE_LIST_FIELD)
    if isinstance(listed, list):
        named.extend(listed)
    named.append(payload.get(CASE_LINK_FIELD))
    return list(dict.fromkeys(str(v).strip().lower() for v in named if v and str(v).strip()))


def is_pir_draft_card(item: Any) -> bool:
    """Whether *item* is a PIR desk draft approval card waiting for a person (#5660)."""
    from app.agents.opencti_pir_desk import DRAFT_APPROVAL_PREFIX

    return str(getattr(item, "correlation_key", None) or "").startswith(DRAFT_APPROVAL_PREFIX) and bool(
        getattr(item, "needs_human", None)
    )


def _discard_option(ask: object) -> tuple[str, str]:
    """The key and label of the discard option of a draft card's *ask*; ``discard`` when it lists none."""
    options = ask.get("options") if isinstance(ask, dict) else None
    for option in options or []:
        if not isinstance(option, dict):
            continue
        key, label = str(option.get("key") or ""), str(option.get("label") or "")
        if DRAFT_DISCARD_OPTION in key.casefold() or DRAFT_DISCARD_OPTION in label.casefold():
            return key, label or key
    return DRAFT_DISCARD_OPTION, "Discard"


def _hand_draft_card(item: Any, case_id: str, *, ended: str, now: datetime) -> bool:
    """Hand a PIR desk draft card of an ending case to the desk (#5660); ``True`` when it is answered discard.

    The draft lives in OpenCTI, so cancelling its card strands it. A draft serving only
    the ended case gets the platform's discard answer: the card reopens to the desk, whose
    "Gate answered" run applies its discard path. A draft that also serves another case or
    the PIR standing case keeps its card open, the ended case named as closed and its
    content flagged for removal; ``ctem_case_id`` moves to a case still served.
    """
    from app.services.decision_ask import MAX_CONTEXT_CHARS, full_context, lead_full_context
    from app.services.work_item import stamped_note

    payload = dict(item.payload or {})
    served = _served_cases(payload)
    others = [c for c in served if c != case_id]
    standing = str(payload.get(STANDING_CASE_FIELD) or "").strip()
    item.last_activity_at = now
    if others or standing:
        payload[CASE_LIST_FIELD] = others
        if others:
            payload[CASE_LINK_FIELD] = others[0]
        else:
            payload.pop(CASE_LINK_FIELD, None)
        payload[CLOSED_CASES_FIELD] = list(dict.fromkeys([*(payload.get(CLOSED_CASES_FIELD) or []), case_id]))
        item.payload = payload
        named = [f"CTEM case {c}" for c in others] + ([f"the PIR standing case {standing}"] if standing else [])
        line = DRAFT_KEPT_NOTE.format(case_id=case_id, ended=ended, others=", ".join(named))
        if isinstance(item.ask, dict) and item.ask:
            item.ask = lead_full_context(dict(item.ask), line, full_context(item.ask), MAX_CONTEXT_CHARS)
        note = stamped_note(line, now)
        item.description = f"{note}\n\n{item.description}" if item.description else note
        return False
    key, label = _discard_option(item.ask)
    words = DRAFT_DISCARD_TEXT.format(case_id=case_id, ended=ended)
    answer: dict[str, Any] = {
        "answered_at": now.isoformat(),
        "option": key,
        "label": label,
        "text": words,
        "answered_by": DRAFT_DISCARD_BY,
        "actor": DRAFT_DISCARD_BY,
    }
    question = (item.ask or {}).get("question") if isinstance(item.ask, dict) else None
    if question:
        answer["question"] = question
    payload["answer"] = answer
    item.payload = payload
    note = stamped_note(f"ANSWERED by {DRAFT_DISCARD_BY}: [{key}] {label}: {words}", now)
    item.description = f"{note}\n\n{item.description}" if item.description else note
    item.status = "open"
    item.needs_human = None
    item.ask = None
    item.blocked_on = None
    item.blocked_on_refs = None
    item.blocked_reason = None
    item.claimed_by_agent_id = None
    item.claimed_by_run_id = None
    item.claimed_at = None
    return True


def is_payload_linked_card(item: Any, case_id: str) -> bool:
    """Whether *item* is a card waiting for a person that names *case_id* in its payload only (#5672).

    A PIR desk card (a draft, a rule, an entity) is keyed on its own subject and names the cases it
    serves in ``ctem_case_ids`` / ``ctem_case_id``; a case's own decision is keyed on the case.
    """
    if not getattr(item, "needs_human", None):
        return False
    if case_id in str(getattr(item, "correlation_key", None) or "").lower():
        return False
    return case_id in _served_cases(getattr(item, "payload", None))


#: The note on a card handed to the survivor of a merge (#5672).
MERGED_CARD_NOTE = "CTEM case {case_id} was merged into {survivor_id}: this card now serves the surviving case."


def _hand_to_survivor(item: Any, case_id: str, survivor_id: str, *, now: datetime) -> None:
    """Re-point a card of a merged-away case to the survivor (#5672): the survivor named once, in its place."""
    from app.services.work_item import stamped_note

    payload = dict(item.payload or {})
    served = [survivor_id if c == case_id else c for c in _served_cases(payload)]
    served = list(dict.fromkeys(served))
    payload[CASE_LIST_FIELD] = served
    payload[CASE_LINK_FIELD] = served[0]
    item.payload = payload
    item.last_activity_at = now
    line = MERGED_CARD_NOTE.format(case_id=case_id, survivor_id=survivor_id)
    note = stamped_note(line, now)
    item.description = f"{note}\n\n{item.description}" if item.description else note


def _publish_handed_cards(db: Any, answered: dict[Any, str]) -> None:
    """Raise the answered status events of the discarded draft cards once the caller's commit lands (#5660)."""
    if not answered:
        return
    session = getattr(db, "sync_session", None)
    if session is None:
        return
    from sqlalchemy import event

    pending = dict(answered)

    async def _publish() -> None:
        from app.services.work_item import publish_transition

        for card_id, status in pending.items():
            await publish_transition(card_id, previous_status=status, answered=True)

    def _after_commit(_session: Any) -> None:
        try:
            asyncio.get_running_loop().create_task(_publish())
        except RuntimeError:  # no loop: the answer is stored, only its event is lost
            logger.debug("PIR desk draft card events not raised: no running loop")

    event.listen(session, "after_commit", _after_commit, once=True)


async def cancel_case_work(
    db: AsyncSession,
    case: Any,
    *,
    item_result: str,
    timer_outcome: str,
    now: datetime,
    keep_held: bool = False,
    count_decision: bool = False,
    filed_before: datetime | None = None,
    ended: str | None = None,
    survivor_id: Any = None,
) -> tuple[list[Any], list[Any]]:
    """Cancel the open work items and armed timers of *case*; answers ``(items, timers)`` cancelled (#2494).

    The case's work items are those :func:`_belongs_to` names and the open items that wait on
    them through ``blocked_on`` (:func:`_waiting_items`, #4202): a past-due advisory on the
    case's loop item, a gate-release item on its gate. The fleet health ``past_due`` cards
    about any item it cancels end too, with the same result, whether or not they wait on it
    (:func:`_cancel_past_due_cards`, #4383); a card in hand stays with its run.

    The one write of the three paths that end a case: a delete, a resolve on a retired
    asset and a person's (or an agent's) move into a closed state. Every item is
    cancelled with *item_result* and ``needs_human`` cleared, so the bell stops asking;
    every armed timer is cancelled with *timer_outcome*. *keep_held* leaves an item a
    run holds (claimed or in progress) to that run: an agent that closes the case from
    the run answering one of its gates completes that item itself. A cancelled item
    that waited on a grouped decision leaves that group's card, and a group left with
    no live case is closed (#2816). *count_decision* (a close, never a delete): the
    case's ``<key>:case:<id>`` loop item it cancelled writes its ROI record, so a case
    taken to a decision counts even when its item ends cancelled (#3251). *keep_held* also
    leaves an item an active flow run holds (its work-item trigger claims it with no run
    named on the item, #3560). *filed_before* (the cleanup of an earlier close, #3560): an
    item or a timer created after it is new work and stays.

    *ended* (a close or a delete: how the case ended, e.g. ``moved to resolved``) hands every
    PIR desk draft approval card of the case to the desk instead of cancelling it (#5660): the
    draft lives in OpenCTI and a cancelled card strands it (:func:`_hand_draft_card`). Every
    item it cancels has its ``blocked_reason`` cleared, so the page never shows a stale wait.

    *survivor_id* (a merge, #5672): every card waiting for a person that names the case in its
    payload only (a PIR desk draft or rule card, :func:`is_payload_linked_card`) is re-pointed to
    the survivor and kept open instead of cancelled; the case's own decisions end as before.
    """
    from app.models.platform_timer import TIMER_CANCELLED

    # The cleanup of an earlier close (bounded) reads the rows locked and fresh: a requeue it races is seen.
    open_items = await (_open_items(db, case, lock=True) if filed_before is not None else _open_items(db, case))
    candidates = [i for i in open_items if _filed_by(i, filed_before)]
    flow_held = await _flow_held_ids(db, candidates) if keep_held else set()
    items = [
        i
        for i in candidates
        if not (
            keep_held
            and i.status in ("claimed", "in_progress")
            and (i.claimed_by_run_id is not None or str(i.id) in flow_held)
        )
    ]
    if survivor_id is not None:
        case_id, survivor = str(case.id).strip().lower(), str(survivor_id).strip().lower()
        handed = [i for i in items if is_payload_linked_card(i, case_id)]
        for card in handed:
            _hand_to_survivor(card, case_id, survivor, now=now)
        items = [i for i in items if i not in handed]
    if ended is not None:
        case_id = str(case.id).strip().lower()
        answered: dict[Any, str] = {}
        for card in [i for i in items if is_pir_draft_card(i)]:
            previous = card.status
            if _hand_draft_card(card, case_id, ended=ended, now=now):
                answered[card.id] = previous
        items = [i for i in items if not is_pir_draft_card(i) and i.id not in answered]
        _publish_handed_cards(db, answered)
    # Read before the clear below: a grouped decision names its group in blocked_reason (#2816).
    groups = [
        str(g)
        for i in items
        if str(getattr(i, "blocked_reason", None) or "").startswith(stale_decisions.GROUPED_REASON_LEAD)
        for g in (getattr(i, "blocked_on", None) or [])
    ]
    for item in items:
        item.status = "cancelled"
        item.needs_human = False
        item.completed_at = now
        item.result = item_result.strip()
        # A cancelled item waits on nothing (#5660): its old wait never stays on the page.
        item.blocked_reason = None
    await _cancel_past_due_cards(db, items, item_result.strip(), now=now)
    if count_decision:
        await _record_decisions(db, items)
    if groups:
        await decision_group_cards.prune_groups(db, groups, now=now)
    timers = [t for t in await _armed_timers(db, case) if _filed_by(t, filed_before)]
    for timer in timers:
        timer.state = TIMER_CANCELLED
        timer.outcome = timer_outcome
        timer.ended_at = now
    return items, timers


async def _signals(db: AsyncSession, case_id: uuid.UUID) -> list[Any]:
    from app.models.ctem_signal import CtemSignal

    return list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case_id))).scalars())


async def plan(db: AsyncSession, case: CtemCase, history: list[CtemCaseEvent]) -> CaseDeletion:
    """What deleting *case* removes, read without writing."""
    members = (await db.execute(select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == case.id))).all()
    created = getattr(case, "created_at", None)
    return CaseDeletion(
        id=str(case.id),
        title=case.title,
        state=case.state,
        keys=list(case.keys or []),
        opened_by=origin(history),
        severity=getattr(case, "severity", None),
        created_at=created.isoformat() if created else None,
        members=len(members),
        events=len(history),
        work_items=[i.correlation_key for i in await _open_items(db, case)],
        timers=[t.correlation_key for t in await _armed_timers(db, case)],
        signals=[] if getattr(case, "demo", False) else [str(s.id) for s in await _signals(db, case.id)],
        threat_package=case_facts.threat_package_of(history),
    )


def deleted_case_text(case_id: str, row: Any) -> str:
    """The answer of a case read on a deleted case, from its delete audit row (#2328)."""
    at = getattr(row, "created_at", None)
    details = getattr(row, "details", None) or {}
    when = at.isoformat() if at else "an unknown time"
    who = getattr(row, "user_email", None) or "an administrator"
    text_out = f"Case {case_id} was deleted on {when} by {who}"
    reason = details.get("reason")
    text_out += f" ({reason})." if reason else "."
    case = details.get("case") or {}
    title, path = case.get("title") or getattr(row, "entity_name", None), details.get("trigger_path")
    if title or path:
        # #2880: what it was, never more than its title and path.
        text_out += " It was" + (f" {title!r}" if title else " a case") + (f" on path {path}" if path else "") + "."
    package = (details.get("case") or {}).get("threat_package")
    if package:
        name = f" {package['name']}" if package.get("name") else ""
        text_out += (
            f" Its threat package{name} (Grouping {package.get('grouping_id')}, "
            f"page {package.get('url') or 'none'}) is left in OpenCTI."
        )
    return text_out + " A new case on the same fix has a new id: find it with list_ctem_cases."


async def deleted_with_prefix(db: AsyncSession, prefix: str, *, limit: int = 5) -> list[uuid.UUID]:
    """The deleted case ids that start with *prefix* (#2880), from their delete audit rows, at most *limit*.

    A case read by an 8+ character prefix of a deleted case answers its tombstone, as a full id
    does (#2328), never a bare miss. *prefix* follows ``organization_asset_store.id_prefix``.
    """
    from sqlalchemy import String, cast

    from app.models.audit_log import AuditLog
    from app.services.inventory.asset_store import id_prefix

    text = id_prefix(prefix)
    if text is None:
        return []
    rows = await db.execute(
        select(AuditLog.entity_id)
        .where(
            AuditLog.entity_type == "ctem_case",
            AuditLog.action == "delete",
            cast(AuditLog.entity_id, String).like(f"{text}%"),
        )
        .distinct()
        .limit(max(1, limit))
    )
    return [r for r in rows.scalars() if r is not None]


async def deleted_case_answer(db: AsyncSession, case_id: uuid.UUID) -> str | None:
    """What a case read answers for *case_id* when a delete removed it, else ``None``."""
    from app.models.audit_log import AuditLog

    row = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.entity_type == "ctem_case", AuditLog.action == "delete", AuditLog.entity_id == case_id)
            .order_by(AuditLog.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return deleted_case_text(str(case_id), row) if row is not None else None


async def _release_signals(db: AsyncSession, case_ids: list[uuid.UUID], *, now: datetime) -> list[uuid.UUID]:
    """Send the signals of the deleted cases back to the scope gate (state ``new``, no case, no decision).

    One UPDATE for every case, no gate run and no remote read inside the delete:
    deciding each signal here read OpenCRQ once per signal and held the row locks
    for minutes on a case with a thousand signals (#1950). The released signals
    are decided again after the commit by :func:`decide_released`. Answers their ids.
    """
    from app.models.ctem_signal import CtemSignal

    if not case_ids:
        return []
    await _bound_lock_wait(db)
    ids = list((await db.execute(select(CtemSignal.id).where(CtemSignal.case_id.in_(case_ids)))).scalars())
    if ids:
        await db.execute(
            update(CtemSignal)
            .where(CtemSignal.id.in_(ids))
            # #4972: the recheck clock restarts too, so the background re-decision gets its grace first.
            .values(case_id=None, state="new", decision=None, updated_at=now, gate_attempted_at=now)
            .execution_options(synchronize_session=False)
        )
    return ids


#: How long a delete waits for a signal row another writer holds (a CTEM recompute) before it answers busy.
LOCK_TIMEOUT = "10s"
#: What a delete answers when another writer held the signal rows past :data:`LOCK_TIMEOUT`.
LOCK_BUSY_DETAIL = (
    "The signals of these cases are being updated by a CTEM recompute; nothing was deleted. Try again in a minute."
)


def is_lock_wait(exc: BaseException) -> bool:
    """A PostgreSQL lock or statement timeout (``55P03`` lock_not_available, ``57014`` query_canceled)."""
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(getattr(orig, "__cause__", None), "sqlstate", None)
    return (
        code in {"55P03", "57014"}
        or "LockNotAvailable" in type(orig).__name__
        or "QueryCanceled" in type(orig).__name__
    )


async def _bound_lock_wait(db: AsyncSession) -> None:
    """Fail fast with :data:`LOCK_BUSY_DETAIL` instead of queueing behind a long recompute (#1950)."""
    bind = getattr(db, "bind", None)
    if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
        await db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))


#: How many released signals one transaction of :func:`decide_released` decides.
DECIDE_BATCH = 200


async def decide_released(signal_ids: list[uuid.UUID], *, sessions: Any = None) -> int:
    """The signals a case delete released, decided again by the scope gate after its commit.

    Runs in its own sessions, :data:`DECIDE_BATCH` signals per transaction, the
    OpenCRQ read once per reader per batch (``_decide_again``). A released signal
    is never put in a case here: the scheduled case sweep groups the confirmed
    ones by fix key. A failure, or a task lost to a restart, leaves the rest
    ``new``: the scheduled ``scope_gate_store.recheck_new`` decides them on
    the next case sweep past its grace. Answers how many were decided.
    """
    from app.models.ctem_signal import CtemSignal

    if sessions is None:
        from app.core.database import async_session as sessions
    decided = 0
    for start in range(0, len(signal_ids), DECIDE_BATCH):
        chunk = signal_ids[start : start + DECIDE_BATCH]
        try:
            async with sessions() as db:
                rows = list(
                    (
                        await db.execute(select(CtemSignal).where(CtemSignal.id.in_(chunk), CtemSignal.state == "new"))
                    ).scalars()
                )
                await gate_store._decide_again(db, rows)
                await db.commit()
                decided += len(rows)
        except Exception:
            logger.warning("CTEM signals released by a case delete: gate not run on %d", len(chunk), exc_info=True)
    return decided


_DECIDING: set[asyncio.Task[int]] = set()


def schedule_decide_released(signal_ids: list[uuid.UUID]) -> asyncio.Task[int] | None:
    """Start :func:`decide_released` in the background once the delete committed; ``None`` when nothing to decide."""
    if not signal_ids:
        return None
    task = asyncio.create_task(decide_released(list(signal_ids)), name="ctem-case-delete-decide")
    _DECIDING.add(task)
    task.add_done_callback(_DECIDING.discard)
    return task


def hand_off_released(result: dict[str, Any]) -> dict[str, Any]:
    """After the commit of :func:`delete_cases`: schedule the re-decision of its released signals.

    Every caller (the REST route, the ``delete_ctem_cases`` agent tool) calls it once the
    delete committed. It drops the ids from *result* and answers it with ``released``
    (their count), so no caller leaves released signals ``new`` or echoes thousands of ids.
    """
    released = result.pop("released_signals", [])
    schedule_decide_released(released)
    result["released"] = len(released)
    return result


def _package_draft(url: Any) -> str:
    """The draft id of a package recorded with its OpenCTI draft page, ``""`` otherwise (#2397)."""
    page = str(url or "").strip()
    if not page or ctem_threat_package.DRAFT_URL.match(page) is None:
        return ""
    return page.rstrip("/").split("/data/import/draft/", 1)[1].split("/", 1)[0].lower()


#: Most coverage writes one delete runs at once (#2397).
COVERAGE_CONCURRENCY = 8
#: What the summary says when the administrator has no OpenCTI access (#2397).
COVERAGE_NO_ACCESS = "not turned off: no OpenCTI access for this administrator; turn it off in OpenCTI"


async def retire_coverage(
    cred: tuple[str, dict[str, str]] | None, package: dict[str, Any] | None, *, dry_run: bool
) -> dict[str, Any] | None:
    """Turn off the security coverage of a deleted case's threat package (#2397); what was done, ``None`` without one.

    *cred* is the administrator's own OpenCTI access (``user_creds``). The write
    runs in the package's draft while the package is drafted, then live when
    that draft is gone (validated or deleted). The Grouping is kept (#2335). A
    dry run calls nothing. A failure never stops the delete: it is named.
    """
    coverage_id = str((package or {}).get("coverage_id") or "").strip()
    if not coverage_id:
        return None
    draft_id = _package_draft((package or {}).get("url"))
    out: dict[str, Any] = {"id": coverage_id, "draft_id": draft_id or None}
    if dry_run:
        return {**out, "action": COVERAGE_WOULD_DISABLE}
    if cred is None:
        return {**out, "action": COVERAGE_NO_ACCESS}
    from app.core.utils import format_exception_message

    base_url, headers = cred
    errors: list[str] = []
    for context in [draft_id, ""] if draft_id else [""]:
        try:
            err = await package_reads.disable_coverage_enrichment(base_url, headers, coverage_id, context)
        except Exception as exc:
            err = format_exception_message(exc)
        if err is None:
            where = f"in draft {context}" if context else "live"
            return {**out, "action": f"{COVERAGE_DISABLED} ({where})"}
        errors.append(f"{'draft ' + context if context else 'live'}: {err}"[:300])
    logger.warning("CTEM case delete: coverage %s not turned off: %s", coverage_id, "; ".join(errors))
    return {**out, "action": "not turned off, turn it off in OpenCTI: " + "; ".join(errors)}


async def _retire_coverages(
    db: AsyncSession, actor: Any, packages: list[dict[str, Any] | None], *, dry_run: bool
) -> list[dict[str, Any] | None]:
    """:func:`retire_coverage` for every package, :data:`COVERAGE_CONCURRENCY` at a time, in order.

    The access is read once on *db*; the writes run concurrently with no session.
    """
    if dry_run or not any((p or {}).get("coverage_id") for p in packages):
        return [await retire_coverage(None, p, dry_run=dry_run) for p in packages]
    from app.core.utils import format_exception_message

    try:
        cred = await product_credentials.user_creds(db, str(getattr(actor, "id", "") or ""), "opencti")
    except Exception as exc:
        logger.info("CTEM case delete: OpenCTI access unreadable: %s", format_exception_message(exc))
        cred = None
    gate = asyncio.Semaphore(COVERAGE_CONCURRENCY)

    async def one(package: dict[str, Any] | None) -> dict[str, Any] | None:
        async with gate:
            return await retire_coverage(cred, package, dry_run=False)

    return list(await asyncio.gather(*(one(p) for p in packages)))


async def delete_cases(
    db: AsyncSession,
    cases: list[CtemCase],
    *,
    actor: Any,
    reason: str | None = None,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Delete *cases* as the administrator *actor* (a ``User``); the caller commits.

    Answers ``{dry_run, count, cases: [summary], released_signals: [ids]}``. A dry
    run writes nothing. The caller commits, then hands ``released_signals`` to
    :func:`schedule_decide_released`: no signal is decided and no case is opened
    inside the delete.
    """
    from app.services.audit import log_audit

    now = now or datetime.now(UTC)
    history = await _events(db, [c.id for c in cases])
    summaries: list[dict[str, Any]] = []
    actor_name = getattr(actor, "email", None) or str(getattr(actor, "id", "an administrator"))
    note = (reason or "").strip()
    deletions = [await plan(db, case, history.get(case.id, [])) for case in cases]
    # The coverages are turned off before any row lock is taken (#1950), all
    # cases at once: a delete refused afterwards (409) leaves them off, which
    # only stops an unattended scenario and is undone with one update.
    # A demo case's threat package is its source's (#3475): its coverage is never touched.
    packages = [None if getattr(c, "demo", False) else d.threat_package for c, d in zip(cases, deletions, strict=True)]
    retired = await _retire_coverages(db, actor, packages, dry_run=dry_run)
    for case, deletion, coverage in zip(cases, deletions, retired, strict=True):
        deletion.coverage = coverage
        summaries.append(deletion.summary())
        if dry_run:
            continue
        await cancel_case_work(
            db,
            case,
            item_result=CANCELLED_ITEM_RESULT.format(case_id=case.id, actor=actor_name, reason=note),
            timer_outcome=CANCELLED_TIMER_OUTCOME.format(case_id=case.id),
            now=now,
            # A PIR desk draft card goes to the desk, never cancelled with the case (#5660).
            ended="deleted",
        )
        await log_audit(
            db,
            user=actor,
            action="delete",
            entity_type="ctem_case",
            entity_id=case.id,
            entity_name=case.title[:255] if case.title else None,
            summary=f"Deleted CTEM case {case.title!r}" + (f": {note}" if note else ""),
            details={
                "reason": note or None,
                "case": deletion.summary(),
                "deleted_at": now.isoformat(),
                # #2880: the path the case came from, for the tombstone and the purge's breakdown.
                "trigger_path": getattr(case, "trigger_path", None),
            },
        )
    released: list[uuid.UUID] = []
    if not dry_run:
        # A demo case holds no signal of its own (#3475): nothing goes back to the gate for it.
        released = await _release_signals(db, [c.id for c in cases if not getattr(c, "demo", False)], now=now)
        for case in cases:
            await db.delete(case)
        await db.flush()
    return {"dry_run": dry_run, "count": len(summaries), "cases": summaries, "released_signals": released}
