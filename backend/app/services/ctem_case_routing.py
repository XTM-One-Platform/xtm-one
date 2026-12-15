# SPDX-License-Identifier: Apache-2.0

"""Which fleet runs a CTEM case, and the catch-up of the cases nobody runs (#1390, #1966).

dev-docs/ctem-fleets.md section 14: a fleet declares the trigger paths whose
cases it runs (``Fleet.case_ownership``: ``paths`` null for every path, or a
list; ``key`` the prefix of its case work items). The built-in declarations
are seeded from ``BUILTIN_FLEETS`` (the CTEM loop: every path; Vulnerability
management: ``new_vulnerability``); a fork copies its source's, an
administrator sets one on any other fleet (``PUT /fleets/{id}/case-ownership``).
A declaration counts only while one of the fleet's home members holds an
enabled "Case opened or reopened" automation. Exactly one fleet runs a case:

- :func:`owner_of` is the routing table (pure). Precedence, among the active
  declarations holding the path: a list of paths beats every path; then a
  fleet that is not built-in beats a built-in one (a fork takes over from its
  source); then the oldest fleet, then the token. With no active declaration
  the case belongs to the CTEM loop (inactive: the case page says so).
- :func:`stamp_owners` writes ``owner_fleet`` (the owner token, :func:`token_of`)
  on the case events about to be published; each fleet's "Case opened or
  reopened" automation filters on its own token.
- :func:`catch_up` starts the loop of the open cases their owner never took
  (case events fire once, so a case opened before its fleet was enabled was
  never heard): on fleet enable, pause and reset (the paths a fleet gives
  back are taken by the next owner at once), on an ownership change, and on
  the scheduled case sweep (hourly by default, ``CTEM_CASE_SWEEP_SECONDS``).
  Idempotent (an ``owner_requested`` case event per owner, an open
  ``<key>:case:<id>`` item of ANY declared key blocks a second run), bounded
  (``CATCH_UP_BATCH``), P1 first, then the soonest SLA. An ask no case
  automation answered (no run of the case since it, no open item) is made
  again after ``REASK_AFTER_SECONDS``, under a new event id, ``MAX_ASKS`` in
  all: a delivery lost to an exhausted pool never leaves a case unowned (#2101).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections.abc import Iterable, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.agents.builtin_agents import (CTEM_CASE_ASSIGNMENT_NAME,
                                       CTEM_LOOP_CASE_FLEET)
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The payload key a case event carries its owner under (a filter key of every case event).
OWNER_KEY = "owner_fleet"
#: The case event recording that the catch-up asked the owner to run the case.
OWNER_REQUESTED = "owner_requested"
#: Most cases one catch-up pass starts.
CATCH_UP_BATCH = 100
#: Most open cases one pass reads (the most urgent first).
SCAN_MAX = 2000
#: An ask no case automation answered (its event lost, #2101) is made again after this long...
REASK_AFTER_SECONDS = 15 * 60
#: ... at most this many asks in all per case and owner.
MAX_ASKS = 3
#: The owner token of a fleet that is not built-in: its id (a fork's slug is unique per owner only).
CUSTOM_OWNER_PREFIX = "fleet:"
_SEVERITY_ORDER = {"P1": 0, "P2": 1, "P3": 2}
_FAR_PAST = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class CaseFleet:
    """One fleet's case declaration, as routing reads it."""

    token: str
    fleet_id: str
    slug: str
    name: str
    paths: tuple[str, ...] | None
    key: str
    is_builtin: bool
    created_at: datetime
    active: bool


def token_of(fleet: Any) -> str:
    """The ``owner_fleet`` value of *fleet*: its slug when built-in, ``fleet:<id>`` otherwise."""
    if getattr(fleet, "is_builtin", False):
        return str(fleet.slug)
    return f"{CUSTOM_OWNER_PREFIX}{fleet.id}"


def listener_filter(token: str) -> dict[str, Any]:
    """The payload filter of the "Case opened or reopened" automation of the fleet holding *token*."""
    return {OWNER_KEY: {"eq": token}}


def parse_declaration(value: Any) -> tuple[tuple[str, ...] | None, str] | None:
    """``(paths, key)`` of a stored ``case_ownership``, ``None`` when unset or unreadable."""
    if not isinstance(value, dict):
        return None
    key = value.get("key")
    if not isinstance(key, str) or not key:
        return None
    paths = value.get("paths")
    if paths is None:
        return None, key
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        return None
    return tuple(paths), key


def _rank(fleet: CaseFleet) -> tuple[int, int, datetime, str]:
    created = fleet.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return (0 if fleet.paths is not None else 1, 1 if fleet.is_builtin else 0, created or _FAR_PAST, fleet.token)


def owner_fleet(trigger_path: str | None, fleets: Iterable[CaseFleet]) -> CaseFleet | None:
    """The active fleet that runs a case on *trigger_path*, by the precedence of the module docstring."""
    holding = [f for f in fleets if f.active and (f.paths is None or trigger_path in f.paths)]
    return min(holding, key=_rank) if holding else None


def owner_of(trigger_path: str | None, fleets: Iterable[CaseFleet]) -> str:
    """The owner token of a case on *trigger_path*; the CTEM loop's when no active fleet holds it."""
    found = owner_fleet(trigger_path, fleets)
    return found.token if found is not None else CTEM_LOOP_CASE_FLEET


async def case_fleets(db: AsyncSession) -> list[CaseFleet]:
    """Every live fleet declaring case ownership, ``active`` when a home member's case automation is on."""
    from app.models.assignment import Assignment
    from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember

    rows = (
        (await db.execute(select(Fleet).where(Fleet.is_archived.is_(False), Fleet.case_ownership.is_not(None))))
        .scalars()
        .all()
    )
    declared = [(f, parse_declaration(f.case_ownership)) for f in rows]
    declared = [(f, d) for f, d in declared if d is not None]
    if not declared:
        return []
    on = {
        fid
        for (fid,) in (
            await db.execute(
                select(FleetMember.fleet_id)
                .join(Assignment, Assignment.agent_id == FleetMember.agent_id)
                .where(
                    FleetMember.fleet_id.in_([f.id for f, _ in declared]),
                    FleetMember.role == FLEET_ROLE_MEMBER,
                    Assignment.name == CTEM_CASE_ASSIGNMENT_NAME,
                    Assignment.enabled.is_(True),
                )
                .distinct()
            )
        ).all()
    }
    return [
        CaseFleet(
            token=token_of(f),
            fleet_id=str(f.id),
            slug=str(f.slug),
            name=str(f.name),
            paths=decl[0],
            key=decl[1],
            is_builtin=bool(f.is_builtin),
            created_at=f.created_at,
            active=f.id in on,
        )
        for f, decl in declared
    ]


async def _fleets_now() -> list[CaseFleet]:
    from app.core.database import async_session

    async with async_session() as db:
        return await case_fleets(db)


async def stamp_owners(datas: Iterable[MutableMapping[str, Any]], *, fleets: list[CaseFleet] | None = None) -> None:
    """Write ``owner_fleet`` on every case event payload in *datas* that has a ``case_id``. Never raises.

    An unreadable routing leaves the payload unstamped: the CTEM loop's
    filter (``owner_fleet`` is ``ctem-loop`` or absent) still takes it.
    """
    pending = [d for d in datas if d.get("case_id") and OWNER_KEY not in d]
    if not pending:
        return
    if fleets is None:
        try:
            fleets = await _fleets_now()
        except Exception:
            logger.warning("CTEM case owners not computed; the CTEM loop takes the events", exc_info=True)
            return
    for data in pending:
        data[OWNER_KEY] = owner_of(data.get("trigger_path"), fleets)


def _catch_up_event_id(case_id: object, owner: str, attempt: int = 0) -> str:
    """The event id of the catch-up's ask *attempt* (0: the first) of *case_id* to *owner*.

    Stable per ask, so a publish repeated within one pass is one delivery; a
    new ask after an unanswered one gets a new id, so the run dedupe of the
    first never swallows it (#2101).
    """
    seed = f"catch-up\n{case_id}\n{owner}" + (f"\n{attempt}" if attempt else "")
    digest = hashlib.sha256(seed.encode()).hexdigest()[:32]
    return f"ctem-case-{digest}"


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def _answered_case_ids(db: AsyncSession, asks: dict[str, datetime | None]) -> set[str]:
    """The case ids (keys of *asks*) a case automation already takes (*asks*: case id -> its last ask, None: never asked).

    A run of any fleet's "Case opened or reopened" automation about the case
    that is still waiting or working (queued, pending, delayed, running,
    awaiting a person) answers any ask, first or again, whatever its creation
    time: its worker will run the case, a second ``ctem_case.opened`` would
    only start a second run (#2319). A run that ended answers an ask made
    before it was created. A run that failed or was cancelled does not (the
    event got no answer from it), and neither does a run that expired in the
    queue before any worker started it (``skipped``, ``expired_not_started``,
    #2234), nor a run the delivery queue dropped before it started (``skipped``
    with the ``QUEUE_DROP_ERROR_PREFIX`` error: trimmed ``queue full``, evicted
    by ``drop_oldest``, #2693): its case is asked again by the next pass.

    A batch run (and the remainder run a split hands the rest of its list to)
    names only its first case in its context: every case its payload lists
    counts as that run's case, so a case further down a waiting batch is never
    asked again while the batch waits (#2447).
    """
    if not asks:
        return set()
    from app.models.assignment import Assignment, AssignmentRun
    from app.services import event_batching
    from app.services.assignment_engine import (ACTIVE_RUN_STATUSES,
                                                QUEUE_DROP_ERROR_PREFIX,
                                                QUEUED_RUN_STATUS)
    from app.services.orchestration_adapters.assignment import \
        EXPIRED_NOT_STARTED_STOP_REASON
    from sqlalchemy import ColumnElement, or_

    waiting = (*ACTIVE_RUN_STATUSES, QUEUED_RUN_STATUS)
    object_id = AssignmentRun.trigger_context["object_id"].as_string()
    asked_times = [at for at in asks.values() if at is not None]
    in_window: ColumnElement[bool] = AssignmentRun.status.in_(waiting)
    if asked_times:
        in_window = or_(in_window, AssignmentRun.created_at >= min(asked_times))
    rows = (
        await db.execute(
            select(
                object_id,
                AssignmentRun.created_at,
                AssignmentRun.status,
                AssignmentRun.trigger_payload,
                AssignmentRun.error,
            )
            .join(Assignment, Assignment.id == AssignmentRun.assignment_id)
            .where(
                Assignment.name == CTEM_CASE_ASSIGNMENT_NAME,
                in_window,
                AssignmentRun.status.not_in(("failed", "cancelled")),
                or_(
                    AssignmentRun.stop_reason.is_(None),
                    AssignmentRun.stop_reason != EXPIRED_NOT_STARTED_STOP_REASON,
                ),
                or_(
                    object_id.in_(sorted(asks)),
                    # A batch run lists cases past its head in its payload alone (#2447).
                    AssignmentRun.trigger_payload["batch"].as_string() == "true",
                ),
            )
        )
    ).all()
    answered: set[str] = set()
    for cid, created, status, payload, error in rows:
        if status == "skipped" and isinstance(error, str) and error.startswith(QUEUE_DROP_ERROR_PREFIX):
            # Dropped by the delivery queue before any worker started it: no case of it was run (#2693).
            continue
        carried = {str(cid)} if cid else set()
        if isinstance(payload, dict):
            carried |= event_batching.carried_object_ids(payload)
        for case_id in carried & asks.keys():
            if status in waiting:
                answered.add(case_id)
                continue
            asked_at = asks[case_id]
            created_at = _aware(created)
            if asked_at is not None and created_at is not None and created_at >= asked_at:
                answered.add(case_id)
    return answered


@dataclass
class _Asked:
    """The asks of one case to one owner: ``total`` ever made, ``count`` and ``last`` since the last reopen."""

    total: int = 0
    count: int = 0
    last: datetime | None = None


@dataclass
class _AskHistory:
    """The catch-up asks per ``(case id, owner)`` and the last reopen time per case id (#4231)."""

    owners: dict[tuple[str, str], _Asked]
    reopened: dict[str, datetime]


def _ask_history_query(case_ids: list[Any]) -> Any:
    """The ``owner_requested`` events and the reopens (a state event from a closed into an open state) of *case_ids*.

    Rows: ``(case id, to_value, at, kind)``; ``to_value`` is the owner asked on an ask.
    """
    from app.models.ctem_case import CLOSED_STATES
    from sqlalchemy import and_, or_

    return select(CtemCaseEvent.case_id, CtemCaseEvent.to_value, CtemCaseEvent.at, CtemCaseEvent.kind).where(
        CtemCaseEvent.case_id.in_(case_ids),
        or_(
            CtemCaseEvent.kind == OWNER_REQUESTED,
            and_(
                CtemCaseEvent.kind == "state",
                CtemCaseEvent.from_value.in_(CLOSED_STATES),
                CtemCaseEvent.to_value.in_(OPEN_STATES),
            ),
        ),
    )


def _ask_history(rows: Iterable[Any]) -> _AskHistory:
    """Fold the rows of :func:`_ask_history_query` (pure, #4231).

    A reopened case starts a fresh ask budget: an ask made before its last reopen
    counts in ``total`` (so the next ask gets a new event id) but not in ``count``
    or ``last``, and a run that answered it answers nothing after the reopen.
    """
    rows = list(rows)
    reopened: dict[str, datetime] = {}
    for cid, _value, at, kind in rows:
        at = _aware(at)
        if kind != OWNER_REQUESTED and at is not None and (str(cid) not in reopened or at > reopened[str(cid)]):
            reopened[str(cid)] = at
    owners: dict[tuple[str, str], _Asked] = {}
    for cid, owner, at, kind in rows:
        if kind != OWNER_REQUESTED:
            continue
        asked = owners.setdefault((str(cid), owner), _Asked())
        asked.total += 1
        at = _aware(at)
        since = reopened.get(str(cid))
        if since is not None and (at is None or at < since):
            continue
        asked.count += 1
        if asked.last is None or (at is not None and at > asked.last):
            asked.last = at
    return _AskHistory(owners=owners, reopened=reopened)


def _sort_key(case: CtemCase) -> tuple[int, float]:
    due = case.sla_due_at
    if due is not None and due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    return (_SEVERITY_ORDER.get(case.severity or "", 9), due.timestamp() if due else float("inf"))


async def _open_case_item_ids(db: AsyncSession, case_ids: list[str], case_keys: Iterable[str]) -> set[str]:
    """The case ids (among *case_ids*) that already have an open ``<key>:case:<id>`` item of any declared key."""
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem

    # Materialized once: a generator would be spent on the first case id, leaving the others unchecked.
    declared = set(case_keys)
    keys = {f"{key}:case:{cid}": cid for cid in case_ids for key in declared}
    if not keys:
        return set()
    rows = (
        await db.execute(
            select(WorkItem.correlation_key).where(
                WorkItem.correlation_key.in_(sorted(keys)),
                WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
            )
        )
    ).all()
    return {keys[key] for (key,) in rows if key in keys}


async def plan_catch_up(
    db: AsyncSession, *, only: set[str] | None = None, limit: int = CATCH_UP_BATCH, now: datetime | None = None
) -> list[tuple[CtemCase, str]]:
    """The open cases to hand to their active owner, most urgent first: ``(case, owner token)``.

    A case is left out when no active fleet owns it, when it already has an
    open case item (any fleet's), or when the catch-up already asked that
    owner and the ask is answered, recent or spent (:func:`plan_catch_up_asks`).
    *only* narrows to the cases owned by those tokens (the fleet just enabled).
    """
    return [(c, o) for c, o, _ in await plan_catch_up_asks(db, only=only, limit=limit, now=now)]


async def plan_catch_up_asks(
    db: AsyncSession, *, only: set[str] | None = None, limit: int = CATCH_UP_BATCH, now: datetime | None = None
) -> list[tuple[CtemCase, str, int]]:
    """As :func:`plan_catch_up`, with the ask number of each (0: first ask, n: the n-th ask again).

    An owner already asked is asked again when its last ask is older than
    :data:`REASK_AFTER_SECONDS`, no case automation ran the case since that
    ask and fewer than :data:`MAX_ASKS` asks were made: the event of an
    ask whose delivery was lost (#2101) is raised again under a new event id.
    No ask, first or again, is made while a case automation run of the case
    is still queued or running (#2319, :func:`_answered_case_ids`).
    """
    now = now or datetime.now(UTC)
    fleets = await case_fleets(db)
    active = {f.token for f in fleets if f.active}
    if not active:
        return []
    # P1 before P2 before P3 (the labels sort that way), then the soonest SLA; bounded read.
    cases = (
        (
            await db.execute(
                select(CtemCase)
                .where(CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False))
                .order_by(CtemCase.severity.asc().nulls_last(), CtemCase.sla_due_at.asc().nulls_last())
                .limit(SCAN_MAX)
            )
        )
        .scalars()
        .all()
    )
    if not cases:
        return []
    asks = _ask_history((await db.execute(_ask_history_query([c.id for c in cases]))).all())
    reask_before = now - timedelta(seconds=REASK_AFTER_SECONDS)
    picked: list[tuple[CtemCase, str, int]] = []
    # Case id -> its last ask (None: a first ask), each checked against the case runs (#2319).
    pending_asks: dict[str, datetime | None] = {}
    for case in sorted(cases, key=_sort_key):
        owner = owner_of(case.trigger_path, fleets)
        if owner not in active or (only is not None and owner not in only):
            continue
        asked = asks.owners.get((str(case.id), owner))
        total = asked.total if asked is not None else 0
        if asked is not None and asked.count:
            if asked.count >= MAX_ASKS or asked.last is None or asked.last > reask_before:
                continue
            pending_asks[str(case.id)] = asked.last
            picked.append((case, owner, total))
            continue
        # Never asked since its last reopen (#4231): a run of the case created after the reopen
        # answers it (None when never reopened: only a waiting run does). The ask number counts
        # every ask, so the ask made after a reopen gets an event id of its own.
        pending_asks[str(case.id)] = asks.reopened.get(str(case.id))
        picked.append((case, owner, total))
    answered = await _answered_case_ids(db, pending_asks)
    picked = [p for p in picked if str(p[0].id) not in answered]
    taken = await _open_case_item_ids(db, [str(c.id) for c, _, _ in picked], (f.key for f in fleets))
    return [p for p in picked if str(p[0].id) not in taken][:limit]


async def catch_up_places(
    db: AsyncSession, case_ids: Iterable[object], *, now: datetime | None = None
) -> dict[str, dict[str, Any]]:
    """Where each of *case_ids* stands in the catch-up backlog, for the cases still waiting for an ask (#2345).

    A pass asks at most :data:`CATCH_UP_BATCH` cases, most urgent first, so a
    case further down the backlog is not asked yet and nothing else says when
    it will be. The answer, per waiting case id: ``position`` (1: asked by the
    next pass), ``backlog`` (cases waiting in all), ``batch_size``,
    ``passes_ahead`` (full passes before the one that asks it), ``sweep_seconds``
    (the scheduled pass cadence) and ``asked_before`` (asks already made with
    no run, 0 for a case never asked). A case that is not waiting (closed,
    owned by no active fleet, already run, asked recently or asked
    :data:`MAX_ASKS` times) is absent. Never raises: an unreadable backlog
    answers ``{}``, so a case read never fails on it.
    """
    wanted = {str(cid) for cid in case_ids}
    if not wanted:
        return {}
    try:
        backlog = await _backlog_order(db, now=now)
    except Exception:
        logger.warning("CTEM case catch-up backlog unreadable; the case read answers without it", exc_info=True)
        return {}
    from app.services.ctem_case_loop import sweep_seconds

    every = sweep_seconds()
    places: dict[str, dict[str, Any]] = {}
    for index, (cid, attempt) in enumerate(backlog):
        if cid in wanted:
            places[cid] = {
                "position": index + 1,
                "backlog": len(backlog),
                "batch_size": CATCH_UP_BATCH,
                "passes_ahead": index // CATCH_UP_BATCH,
                "sweep_seconds": every,
                "asked_before": attempt,
            }
    return places


#: How long a worker reuses the catch-up backlog order for the case reads (#3164).
BACKLOG_READ_TTL_SECONDS = 20.0
#: Past the window, how long a held order is still served while one refresh reads the next (#4671).
BACKLOG_STALE_SECONDS = 300.0
_backlog_memo: dict[str, tuple[float, list[tuple[str, int]]]] = {}
#: The one read of the order in flight on this worker (#4671): concurrent list pages await it.
_backlog_inflight: dict[str, asyncio.Future[list[tuple[str, int]]]] = {}
#: The background refresh of a stale order, held so it is not collected mid-run.
_backlog_refresh: set[asyncio.Task[None]] = set()


async def _backlog_order(db: AsyncSession, *, now: datetime | None = None) -> list[tuple[str, int]]:
    """The catch-up backlog as ``(case id, asks made)``, most urgent first, for a case read (#3164).

    Reading it walks every open case, its asks and the case automation runs (145 to
    400 ms on a 7k-signal deployment), on every list read. A worker reuses the order
    for :data:`BACKLOG_READ_TTL_SECONDS`: the backlog moves on the scheduled sweep
    (hourly by default) and on an ask, so a place read a few seconds late is still
    the place. A read with its own *now* (a test, a pass) is never memoized.

    On ctem.one the five pages of one list load each read it when the window had
    passed, 0.4 to 1.9 s each on the web loop (#4671). Now one read is in flight per
    worker and the concurrent pages await it; past the window a held order younger
    than :data:`BACKLOG_STALE_SECONDS` is answered at once while one background read
    refreshes it, so a list read never waits on the backlog it read minutes ago.
    """
    if now is not None:
        return await _read_backlog_order(db, now=now)
    held = _backlog_memo.get("order")
    if held is not None:
        age = time.monotonic() - held[0]
        if age < BACKLOG_READ_TTL_SECONDS:
            return held[1]
        if age < BACKLOG_STALE_SECONDS:
            _refresh_backlog_in_background()
            return held[1]
    return await _shared_backlog_read(db)


async def _read_backlog_order(db: AsyncSession, *, now: datetime | None = None) -> list[tuple[str, int]]:
    """One read of the catch-up backlog order (never memoized here)."""
    return [(str(case.id), attempt) for case, _owner, attempt in await plan_catch_up_asks(db, limit=SCAN_MAX, now=now)]


async def _shared_backlog_read(db: AsyncSession) -> list[tuple[str, int]]:
    """The order read once for every caller waiting at the same time on this worker, then memoized."""
    pending = _backlog_inflight.get("order")
    if pending is not None:
        return await asyncio.shield(pending)
    future: asyncio.Future[list[tuple[str, int]]] = asyncio.get_running_loop().create_future()
    _backlog_inflight["order"] = future
    try:
        order = await _read_backlog_order(db)
    except BaseException as exc:
        if not future.done():
            future.set_exception(exc if isinstance(exc, Exception) else RuntimeError("backlog read cancelled"))
            # A waiter that never came must not leave an unretrieved exception behind.
            future.exception()
        raise
    finally:
        if _backlog_inflight.get("order") is future:
            del _backlog_inflight["order"]
    _backlog_memo["order"] = (time.monotonic(), order)
    if not future.done():
        future.set_result(order)
    return order


def _refresh_backlog_in_background() -> None:
    """Start one read of a stale order on a session of its own, unless one is already running."""
    if _backlog_refresh or "order" in _backlog_inflight:
        return

    async def refresh() -> None:
        from app.core.database import async_session

        try:
            async with async_session() as db:
                await _shared_backlog_read(db)
        except Exception:
            logger.warning("CTEM case catch-up backlog refresh failed; the held order is served", exc_info=True)

    task = asyncio.get_running_loop().create_task(refresh(), name="ctem-catch-up-backlog-refresh")
    _backlog_refresh.add(task)
    task.add_done_callback(_backlog_refresh.discard)


async def asks_spent(db: AsyncSession, case_ids: Iterable[object]) -> set[str]:
    """The case ids among *case_ids* the catch-up will never ask again (#2811): an orphan the UI warns about.

    An open case owned by an active fleet whose owner was asked :data:`MAX_ASKS`
    times, with no case automation run answering the last ask and no open case
    item: it left the backlog (:func:`catch_up_places` names no place for it)
    and nothing will run it. Never raises: an unreadable read answers an empty set.
    """
    wanted = {str(cid) for cid in case_ids}
    if not wanted:
        return set()
    try:
        fleets = await case_fleets(db)
        active = {f.token for f in fleets if f.active}
        if not active:
            return set()
        cases = (
            (
                await db.execute(
                    select(CtemCase).where(
                        CtemCase.id.in_([uuid.UUID(cid) for cid in sorted(wanted)]),
                        CtemCase.state.in_(OPEN_STATES),
                        CtemCase.demo.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        owners = {str(c.id): owner_of(c.trigger_path, fleets) for c in cases}
        owners = {cid: owner for cid, owner in owners.items() if owner in active}
        if not owners:
            return set()
        history = _ask_history(
            (await db.execute(_ask_history_query([c.id for c in cases if str(c.id) in owners]))).all()
        )
        # Only the asks made since the case's last reopen count (#4231).
        spent = {
            cid: asked.last
            for (cid, owner), asked in history.owners.items()
            if owners.get(cid) == owner and asked.count >= MAX_ASKS
        }
        if not spent:
            return set()
        answered = await _answered_case_ids(db, spent)
        taken = await _open_case_item_ids(db, sorted(spent), (f.key for f in fleets))
        return set(spent) - answered - taken
    except Exception:
        logger.warning("CTEM case spent asks unreadable; the case read answers without them", exc_info=True)
        return set()


async def with_catch_up(db: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Add the catch-up reading to each open case row of a list or case read (#2811), in place.

    ``catch_up``: its place in the backlog (:func:`catch_up_places`), on a case
    still waiting for an ask. ``catch_up_spent``: true on a case whose asks are
    spent with no run and no open item (:func:`asks_spent`). Absent otherwise.
    """
    ids = [row["id"] for row in rows if row.get("id") and row.get("state") in OPEN_STATES]
    if not ids:
        return
    places = await catch_up_places(db, ids)
    spent = await asks_spent(db, [cid for cid in ids if str(cid) not in places])
    for row in rows:
        cid = str(row.get("id"))
        if cid in places:
            row["catch_up"] = places[cid]
        elif cid in spent:
            row["catch_up_spent"] = True


async def queue_headroom(db: AsyncSession) -> dict[str, int]:
    """How many cases one pass may ask each owner token now without overflowing its queue (#2693).

    A catch-up ask is an ordinary ``ctem_case.opened`` delivered to the owner's
    "Case opened or reopened" automation, under the same ``ASSIGNMENT_QUEUE_MAX_DEPTH``:
    a pass of :data:`CATCH_UP_BATCH` asks could push the queue past it and see its
    own batches trimmed ``skipped: queue full``. Per enabled case automation of a
    home member: the free queue slots (the limit less the runs already queued) times
    the cases one queued run carries (``batch_max_events`` when it batches, else
    one; a split batch keeps one queued run at a time). An owner with several such
    automations takes the smallest, since any of them may receive the event. A case
    left out is not asked (no ``owner_requested`` recorded, no ask spent): the next
    pass asks it. An owner absent from the answer is not bounded.
    """
    from app.core.config import settings
    from app.models.assignment import Assignment, AssignmentRun
    from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
    from app.services import event_batching
    from app.services.assignment_engine import QUEUED_RUN_STATUS
    from sqlalchemy import func

    rows = (
        await db.execute(
            select(Fleet.id, Fleet.slug, Fleet.is_builtin, Assignment.id, Assignment.trigger_config)
            .join(FleetMember, FleetMember.fleet_id == Fleet.id)
            .join(Assignment, Assignment.agent_id == FleetMember.agent_id)
            .where(
                Fleet.is_archived.is_(False),
                Fleet.case_ownership.is_not(None),
                FleetMember.role == FLEET_ROLE_MEMBER,
                Assignment.name == CTEM_CASE_ASSIGNMENT_NAME,
                Assignment.enabled.is_(True),
            )
        )
    ).all()
    if not rows:
        return {}
    counts = (
        await db.execute(
            select(AssignmentRun.assignment_id, func.count())
            .where(
                AssignmentRun.assignment_id.in_(sorted({r[3] for r in rows}, key=str)),
                AssignmentRun.status == QUEUED_RUN_STATUS,
            )
            .group_by(AssignmentRun.assignment_id)
        )
    ).all()
    queued: dict[Any, int] = {aid: int(n) for aid, n in counts}
    max_depth = max(1, int(settings.assignment_queue_max_depth))
    room: dict[str, int] = {}
    for fleet_id, slug, is_builtin, assignment_id, config in rows:
        token = token_of(SimpleNamespace(id=fleet_id, slug=slug, is_builtin=is_builtin))
        batches = isinstance(config, dict) and bool(config.get(event_batching.WINDOW_CONFIG))
        per_run = event_batching.max_events(config) if batches else 1
        free = max(0, max_depth - int(queued.get(assignment_id, 0)))
        cases = free * per_run
        room[token] = min(room.get(token, cases), cases)
    return room


async def catch_up(
    *,
    only: set[str] | None = None,
    now: datetime | None = None,
    outcome: dict[str, int] | None = None,
    deadline: float | None = None,
) -> int:
    """Hand every open case its owner never ran to that owner: one ``ctem_case.opened`` each. Never raises.

    Runs in its own session after the caller's commit (the enabled
    automation must be visible to the dispatcher). Answers how many were raised.
    *outcome*, when given, receives ``planned`` (the cases the pass found to ask)
    and ``left`` (those left to a later pass for their owner's queue headroom,
    no ask spent): the short catch-up of #4021 re-arms on it.

    *deadline* (a ``time.monotonic()`` value, #4084): already past, nothing is read or asked; past it
    after the plan's reads, nothing is asked: the next pass plans again.
    """
    if outcome is not None:
        outcome.update(planned=0, left=0)
    if deadline is not None and time.monotonic() >= deadline:
        return 0
    from app.core.database import async_session
    from app.services import ctem_case_loop as loop
    from app.services.platform_events import publish

    now = now or datetime.now(UTC)
    try:
        async with async_session() as db:
            planned = await plan_catch_up_asks(db, only=only, now=now)
            if outcome is not None:
                outcome["planned"] = len(planned)
            if not planned or (deadline is not None and time.monotonic() >= deadline):
                return 0
            try:
                room = await queue_headroom(db)
            except Exception:
                logger.warning("CTEM case catch-up: queue headroom unreadable, the pass is not bounded", exc_info=True)
                room = {}
            kept: list[tuple[CtemCase, str, int]] = []
            for case, owner, attempt in planned:
                if owner in room:
                    if room[owner] <= 0:
                        continue
                    room[owner] -= 1
                kept.append((case, owner, attempt))
            if outcome is not None:
                outcome["left"] = len(planned) - len(kept)
            if len(kept) < len(planned):
                logger.info(
                    "CTEM case catch-up: %d case(s) left to the next pass, their owner's queue is near its limit",
                    len(planned) - len(kept),
                )
            planned = kept
            if not planned:
                return 0
            out: list[tuple[dict[str, Any], str]] = []
            for case, owner, attempt in planned:
                db.add(
                    CtemCaseEvent(
                        case_id=case.id,
                        actor="system",
                        kind=OWNER_REQUESTED,
                        at=now,
                        to_value=owner,
                        reason="catch-up" if not attempt else f"catch-up, asked again ({attempt + 1}): no run",
                    )
                )
                out.append(({**loop.case_data(case), OWNER_KEY: owner}, _catch_up_event_id(case.id, owner, attempt)))
            await db.commit()
        raised = 0
        for data, event_id in out:
            if await publish(loop.CASE_OPENED, data, event_id=event_id):
                raised += 1
        if raised:
            logger.info("CTEM case catch-up: %d case(s) handed to their fleet", raised)
        return raised
    except Exception:
        logger.warning("CTEM case catch-up failed; the next pass retries", exc_info=True)
        return 0


async def owners_before(db: AsyncSession, fleet: Any | None = None) -> list[CaseFleet] | None:
    """The routing before a fleet change, for :func:`raise_fleet_switches` (#4053); None when nothing can switch.

    Read before the change is written. *fleet* declaring no case ownership cannot move a case
    (its enable, pause or reset changes no routing): None, no read. Never raises.
    """
    if fleet is not None and parse_declaration(getattr(fleet, "case_ownership", None)) is None:
        return None
    try:
        return await case_fleets(db)
    except Exception:
        logger.warning("CTEM case owners before the fleet change unreadable; no owner_changed event", exc_info=True)
        return None


async def raise_fleet_switches(before: list[CaseFleet] | None, *, now: datetime | None = None) -> int:
    """Raise ``ctem_case.owner_changed`` (``owner_kind`` fleet) for each open case whose fleet changed (#4053).

    *before* is :func:`owners_before`, read before the change; the routing after it is read
    now, after the caller's commit. A case whose owning fleet is the same raises nothing.
    The event is stamped with the new owner, so the fleet taking the case hears it. Bounded
    by :data:`SCAN_MAX` open cases; how many were raised. Never raises.
    """
    if before is None:
        return 0
    from app.core.database import async_session
    from app.services import ctem_case_loop as loop

    now = now or datetime.now(UTC)
    try:
        async with async_session() as db:
            after = await case_fleets(db)
            # A path no declaration names routes like any unlisted path (None stands for it).
            named = {p for f in (*before, *after) if f.paths for p in f.paths}
            if all(owner_of(p, before) == owner_of(p, after) for p in (None, *named)):
                return 0
            cases = (
                (
                    await db.execute(
                        select(CtemCase)
                        .where(CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False))
                        .order_by(CtemCase.severity.asc().nulls_last(), CtemCase.sla_due_at.asc().nulls_last())
                        .limit(SCAN_MAX)
                    )
                )
                .scalars()
                .all()
            )
            events = loop.PendingEvents()
            for case in cases:
                old, new = owner_of(case.trigger_path, before), owner_of(case.trigger_path, after)
                loop.queue_owner_changed(
                    events,
                    case,
                    from_owner=old,
                    to_owner=new,
                    owner_kind=loop.OWNER_KIND_FLEET,
                    at=now,
                    owner_fleet=new,
                )
        return await loop.publish_pending(events)
    except Exception:
        logger.warning("CTEM case owner_changed events of a fleet change not raised", exc_info=True)
        return 0


async def catch_up_after_change(fleet: Any, *, before: list[CaseFleet] | None = None) -> int:
    """The catch-up after *fleet*'s case automations or declaration changed; 0 for a fleet declaring none.

    Every owner is caught up, not only *fleet*: the paths a paused fleet gives
    back are taken by the next owner at once, and an enabled fleet takes its own.
    *before* (:func:`owners_before`, read before the change) first raises
    ``ctem_case.owner_changed`` for each open case whose fleet switched (#4053).
    """
    if parse_declaration(getattr(fleet, "case_ownership", None)) is None:
        return 0
    await raise_fleet_switches(before)
    return await catch_up()


async def point_case_listeners(db: AsyncSession, fleet: Any, agent_ids: Iterable[uuid.UUID]) -> int:
    """Point the "Case opened or reopened" automations of *agent_ids* at *fleet*'s owner token.

    A fork's listener copied from its source would hear the source's cases;
    rewritten here, it hears only the cases routed to the fork. Answers how
    many were rewritten. The caller flushes and commits.
    """
    from app.models.assignment import Assignment

    ids = list(agent_ids)
    if not ids:
        return 0
    rows = (
        (
            await db.execute(
                select(Assignment).where(
                    Assignment.agent_id.in_(ids),
                    Assignment.name == CTEM_CASE_ASSIGNMENT_NAME,
                    Assignment.trigger_type == "platform_event",
                )
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        row.trigger_config = {**(row.trigger_config or {}), "filter": listener_filter(token_of(fleet))}
    return len(rows)


async def owner_view(db: AsyncSession, case: CtemCase) -> dict[str, Any]:
    """The case page's owner line: ``{slug, name, active, fleet_id}``; ``active`` false when no active fleet owns it."""
    from app.models.fleet import Fleet

    fleets = await case_fleets(db)
    found = owner_fleet(case.trigger_path, fleets)
    if found is not None:
        return {"slug": found.slug, "name": found.name, "active": True, "fleet_id": found.fleet_id}
    row = (
        await db.execute(
            select(Fleet.id, Fleet.name).where(Fleet.is_builtin.is_(True), Fleet.slug == CTEM_LOOP_CASE_FLEET).limit(1)
        )
    ).first()
    return {
        "slug": CTEM_LOOP_CASE_FLEET,
        "name": row[1] if row else CTEM_LOOP_CASE_FLEET,
        "active": False,
        "fleet_id": str(row[0]) if row else None,
    }
