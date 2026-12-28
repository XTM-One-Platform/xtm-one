# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The webhook calls in PostgreSQL, beside the audit log: how they are written and read.

``webhook_deliveries`` says what a call was; this keeps it, in two tables:

- ``webhook_calls``: one row per call that was refused, accepted unverified,
  started a run or was handed to a channel or an inbox;
- ``webhook_call_counts``: every call, counted per hour, verdict, outcome,
  provider, target and sender address, with how many of them have a row. A
  verified call that matched nothing, was filtered or came twice, and a URL
  check, are kept by their count alone.

Both say what the calls reached (``webhook_call_reach``), named in the same
write; when the names cannot be read the calls are stored without them.

Both follow the audit log's retention (``platform_settings.audit_log_retention_days``)
and its hourly purge (``audit_retention.purge_expired_webhook_calls``). A ceiling
bounds a flood: ``WEBHOOK_CALLS_MAX_ROWS_PER_HOUR`` rows of each kind in one hour.
What is past it is counted, so the page says how many calls have no row.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    Text,
    cast,
    distinct,
    func,
    literal,
    literal_column,
    null,
    select,
    text,
    tuple_,
    union_all,
)
from sqlalchemy import column as sql_column
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.utils import format_exception_message, safe_uuid
from app.models.webhook_call import WebhookCall, WebhookCallCount
from app.services import webhook_call_reach, webhook_deliveries
from app.services.audit_retention import audit_log_retention_days
from app.services.webhook_deliveries import (
    COUNTED_ONLY,
    HANDLED,
    MAX_RUNS_PER_CALL,
    OUTCOMES,
    REFUSED,
    STARTED,
    UNVERIFIED,
    VERDICTS,
    Delivery,
    Late,
    Reached,
)

logger = logging.getLogger(__name__)

#: The distinct (outcome, provider, target, address) counted in one hour and verdict; past it, the outcome alone.
MAX_COUNTERS_PER_HOUR = 500
#: The address of the counter that takes what is past the cap above.
OTHER_ADDRESSES = "*"
#: The verdict the calls the platform could not record are counted under. No call has it.
NOT_RECORDED = "not_recorded"
#: The most targets offered as filter choices, the most called first.
MAX_TARGET_CHOICES = 200
#: The most objects reached offered as filter choices, of every kind together, the most called first.
MAX_REACHED_CHOICES = 500
#: The kinds a filter reads as one, as the page does: a call for an assignment or a flow, an account or a bot.
_SAME_FILTER = {
    webhook_deliveries.FLOW: webhook_deliveries.ASSIGNMENT,
    webhook_deliveries.CHANNEL_BOT: webhook_deliveries.AGENT_ACCOUNT,
    webhook_deliveries.WEBHOOK_SOURCE: webhook_deliveries.SIGNAL_SOURCE,
}

_READ_TIMEOUT_SECONDS = 15.0
_MAX_ADDRESS_CHARS = 64
_MAX_NAME_CHARS = 100

#: One writer at a time, across processes: the two caps are read, then written. Held for one short batch.
_WRITE_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('webhook_calls'))")
_TIMEOUTS = text("SELECT set_config('statement_timeout', :ms, true), set_config('lock_timeout', :ms, true)")

#: ``(hour, verdict, outcome, provider, target, address)``: the key of a count.
_Key = tuple[datetime, str, str, str, str, str]


def max_rows_per_hour() -> int:
    """The most rows of each kind written for one hour."""
    return max(100, min(int(settings.webhook_calls_max_rows_per_hour), 100_000))


def kind_of(verdict: str, outcome: str) -> str | None:
    """The kind of row of such a call, each with its own ceiling; ``None`` when it is only counted."""
    if verdict in (REFUSED, UNVERIFIED):
        return verdict
    if outcome in COUNTED_ONLY:
        return None
    return "runs" if outcome == STARTED else "other"


def _hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


# -- writing ------------------------------------------------------------------


def _key(call: Delivery | WebhookCall) -> _Key:
    at = call.at if isinstance(call, Delivery) else call.received_at
    return (
        _hour(at),
        call.verdict,
        call.outcome,
        call.provider[:_MAX_NAME_CHARS],
        call.target[:_MAX_NAME_CHARS],
        (call.address or "")[:_MAX_ADDRESS_CHARS],
    )


@dataclass(frozen=True)
class _Change:
    """What a stored call says before and after something late joined it."""

    old: _Key
    new: _Key
    reached_before: dict[str, Any] | None
    reached: dict[str, Any] | None


class _Counts:
    """What a batch adds to the counts, within the counters each hour may hold."""

    def __init__(self, stored: Iterable[Any]) -> None:
        self._names: dict[tuple[datetime, str], set[_Key]] = {}
        self._rows: Counter[tuple[datetime, str | None]] = Counter()
        self.added: dict[_Key, list[int]] = {}
        #: What the calls of each count reached, to merge into what it already says.
        self.reached: dict[_Key, list[dict[str, Any]]] = {}
        for *key, kept in stored:
            hour, verdict, outcome, _provider, _target, address = key
            if address != OTHER_ADDRESSES and verdict != NOT_RECORDED:
                self._names.setdefault((hour, verdict), set()).add((*key,))
            self._rows[(hour, kind_of(verdict, outcome))] += kept

    def _place(self, key: _Key) -> _Key:
        hour, verdict, outcome, *_ = key
        names = self._names.setdefault((hour, verdict), set())
        if key not in names:
            if len(names) >= MAX_COUNTERS_PER_HOUR:
                return hour, verdict, outcome, "", "", OTHER_ADDRESSES
            names.add(key)
        return key

    def _add(self, key: _Key, calls: int, kept: int) -> None:
        total = self.added.setdefault(key, [0, 0])
        total[0] += calls
        total[1] += kept

    def _tell(self, key: _Key, reached: Mapping[str, Any] | None, calls: int) -> None:
        tally = webhook_call_reach.counted(reached, calls)
        if tally is None:
            return
        if key[-1] == OTHER_ADDRESSES:
            # Many targets counted together: none is named, and the count says its list is not whole.
            tally = {"objects": [], "cut": True}
        self.reached.setdefault(key, []).append(tally)

    def call(self, key: _Key, ceiling: int, reached: Mapping[str, Any] | None = None) -> bool:
        """Count one call and what it reached; whether it gets a row."""
        group = (key[0], kind_of(key[1], key[2]))
        kept = group[1] is not None and self._rows[group] < ceiling
        self._rows[group] += kept
        placed = self._place(key)
        self._add(placed, 1, int(kept))
        self._tell(placed, reached, 1)
        return kept

    def move(self, change: _Change) -> None:
        """A call that has a row changed outcome, or reached one more object."""
        for key, reached, calls in ((change.old, change.reached_before, -1), (change.new, change.reached, 1)):
            placed = self._place(key)
            self._add(placed, calls, calls)
            self._tell(placed, reached, calls)

    def lost(self, calls: int) -> None:
        self._add((_hour(datetime.now(UTC)), NOT_RECORDED, "", "", "", ""), calls, 0)


def _row(call: Delivery, reached: dict[str, Any] | None) -> dict[str, Any]:
    _hour_of, verdict, outcome, provider, target, address = _key(call)
    return {
        "id": uuid.UUID(call.id),
        "received_at": call.at,
        "route": call.route,
        "target": target,
        "provider": provider,
        "event": call.event,
        "address": address,
        "user_agent": call.user_agent,
        "size": call.size,
        "verdict": verdict,
        "proofs": call.proofs,
        "reason_code": call.reason_code,
        "reason": call.reason,
        "outcome": outcome,
        "runs": [run_id for value in call.runs if (run_id := safe_uuid(value)) is not None],
        "method": call.method,
        "url": call.url,
        "reached": reached,
        "reached_keys": webhook_call_reach.keys_of(reached),
    }


async def _named(db: AsyncSession, groups: list[tuple[Collection[Reached], bool]]) -> list[dict[str, Any] | None]:
    """What each call reached, named; ``None`` for all when the names cannot be read: the calls are stored anyway."""
    try:
        async with db.begin_nested():
            return [*await webhook_call_reach.named(db, groups)]
    except Exception as exc:
        logger.warning("What webhook calls reached is not recorded: %s", format_exception_message(exc))
        return [None] * len(groups)


def _late_object(late: Late) -> list[Reached]:
    object_id = safe_uuid(late.object_id)
    if object_id is None:
        return []
    runs = [late.run_id] if late.run_id else []
    return [Reached(late.kind, str(object_id), STARTED if runs else HANDLED, runs=runs)]


async def _join(db: AsyncSession, late: Late) -> _Change | None:
    """Add a run or an object to the row of its call; what to change in the counts. Raises ``LookupError``."""
    call_id, run_id = safe_uuid(late.call_id), safe_uuid(late.run_id)
    call = await db.get(WebhookCall, call_id) if call_id else None
    if call is None:
        raise LookupError(late.call_id)
    old, before = _key(call), call.reached
    if run_id is not None:
        if run_id not in call.runs and len(call.runs) < MAX_RUNS_PER_CALL:
            call.runs = [*call.runs, run_id]
        call.outcome = STARTED
    objects = _late_object(late)
    if objects:
        (joined,) = await _named(db, [(objects, False)])
        if joined is not None:
            call.reached = webhook_call_reach.merged(before, joined)
            call.reached_keys = webhook_call_reach.keys_of(call.reached)
    await db.flush()
    change = _Change(old, _key(call), before, call.reached)
    return None if change.old == change.new and change.reached_before == change.reached else change


async def _tallies(db: AsyncSession, counts: _Counts) -> dict[_Key, dict[str, Any] | None]:
    """What each count added to says once this batch is merged into it."""
    count = WebhookCallCount
    columns = (count.hour, count.verdict, count.outcome, count.provider, count.target, count.address)
    told = list(counts.reached)
    if not told:
        return {}
    stored = await db.execute(select(*columns, count.reached).where(tuple_(*columns).in_(told)))
    known: dict[_Key, dict[str, Any] | None] = {(*key,): reached for *key, reached in stored.all()}  # type: ignore[misc]
    return {key: webhook_call_reach.merged(known.get(key), *added) for key, added in counts.reached.items()}


async def write(batch: Iterable[Delivery | Late], lost: int, *, timeout: float) -> list[Late]:
    """Store *batch* and the number *lost* in one transaction; what came late for a call that has no row."""
    from app.core.database import async_session

    calls: dict[str, Delivery] = {}
    late_entries: list[Late] = []
    for entry in batch:
        if isinstance(entry, Delivery):
            calls[entry.id] = entry
        elif (call := calls.get(entry.call_id)) is not None:
            if entry.run_id:
                if entry.run_id not in call.runs and len(call.runs) < MAX_RUNS_PER_CALL:
                    call.runs.append(entry.run_id)
                call.outcome = STARTED
            for reached in _late_object(entry):
                webhook_deliveries.reach(call, reached.kind, reached.id, reached.outcome, run_id=entry.run_id or None)
        else:
            late_entries.append(entry)

    orphans: list[Late] = []
    async with async_session() as db:
        await db.execute(_TIMEOUTS, {"ms": str(int(timeout * 1000))})
        await db.execute(_WRITE_LOCK)
        changes = []
        for late in late_entries:
            try:
                change = await _join(db, late)
            except LookupError:
                orphans.append(late)
                continue
            if change is not None:
                changes.append(change)
        named = await _named(db, [(call.reached.values(), call.reached_cut) for call in calls.values()])
        reached_by = dict(zip(calls, named, strict=True))

        count = WebhookCallCount
        hours = {_hour(call.at) for call in calls.values()} | {change.old[0] for change in changes}
        stored = await db.execute(
            select(
                count.hour, count.verdict, count.outcome, count.provider, count.target, count.address, count.kept
            ).where(count.hour.in_(hours))
        )
        counts = _Counts(stored.all())
        for change in changes:
            counts.move(change)
        ceiling = max_rows_per_hour()
        rows = [
            _row(call, reached_by[call.id])
            for call in calls.values()
            if counts.call(_key(call), ceiling, reached_by[call.id])
        ]
        if lost:
            counts.lost(lost)
        if rows:
            await db.execute(insert(WebhookCall), rows)
        if counts.added:
            names = ("hour", "verdict", "outcome", "provider", "target", "address")
            tallies = await _tallies(db, counts)
            upsert = insert(WebhookCallCount).values(
                [
                    {
                        **dict(zip(names, key, strict=True)),
                        "calls": added,
                        "kept": kept,
                        "reached": tallies.get(key),
                    }
                    for key, (added, kept) in counts.added.items()
                ]
            )
            await db.execute(
                upsert.on_conflict_do_update(
                    index_elements=names,
                    set_={
                        "calls": count.calls + upsert.excluded.calls,
                        "kept": count.kept + upsert.excluded.kept,
                        # Merged above under the write lock; nothing told leaves what is stored.
                        "reached": func.coalesce(upsert.excluded.reached, count.reached),
                    },
                )
            )
        await db.commit()
    return orphans


# -- reading ------------------------------------------------------------------


def _reached_objects() -> Any:
    """What an hourly count reached, one row per object in ``value``."""
    objects = func.jsonb_array_elements(WebhookCallCount.reached["objects"])
    return objects.table_valued(sql_column("value", JSONB)).render_derived()


#: What the rows sort on, and the column each reads.
SORT_COLUMNS = {"time": "at", "address": "address", "verdict": "verdict", "outcome": "outcome", "provider": "provider"}


class CallsUnavailableError(RuntimeError):
    """The records cannot be read now: said, never shown as an empty list."""


@dataclass(frozen=True)
class CallFilter:
    """What a reader asks for; an empty value filters nothing."""

    since: datetime | None = None
    until: datetime | None = None
    providers: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    verdicts: tuple[str, ...] = ()
    outcomes: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()
    #: ``kind:id`` of objects the call reached: any of those of a kind, and one of each kind named.
    reached: tuple[str, ...] = ()
    #: A part of the sender address, as typed in a search box.
    address_part: str = ""
    run_id: str = ""
    call_id: str = ""

    @property
    def names_a_call(self) -> bool:
        """Whether one call is asked for, by its id or its run: the counts, which name neither, say nothing of it."""
        return bool(self.run_id or self.call_id)

    @property
    def names_a_sender(self) -> bool:
        """Whether a filter asks what the calls counted together no longer say."""
        return bool(self.providers or self.targets or self.addresses or self.address_part or self.reached)

    def _reached_by_kind(self) -> list[list[str]]:
        kinds: dict[str, list[str]] = {}
        for key in self.reached:
            kind = key.partition(":")[0]
            kinds.setdefault(_SAME_FILTER.get(kind, kind), []).append(key)
        return list(kinds.values())

    def by_reached(self) -> list[Any]:
        """The calls that reached the objects asked for."""
        return [WebhookCall.reached_keys.overlap(keys) for keys in self._reached_by_kind()]

    def counted_calls(self) -> Any:
        """How many calls of an hourly count the filter keeps.

        Exact for one object. An hour does not say which calls reached two
        objects at once: with several, it is the most it can be.
        """
        count = WebhookCallCount
        tallies = []
        for keys in self._reached_by_kind():
            entry = _reached_objects()
            value = entry.c.value
            tallies.append(
                select(func.coalesce(func.sum(cast(value["calls"].astext, BigInteger)), 0))
                .select_from(entry)
                .where((value["kind"].astext + ":" + value["id"].astext).in_(keys))
                .correlate(count)
                .scalar_subquery()
            )
        return func.least(count.calls, *tallies) if tallies else count.calls

    def by_verdict(self, table: Any) -> list[Any]:
        wanted = ((table.verdict, self.verdicts), (table.outcome, self.outcomes))
        return [column.in_(values) for column, values in wanted if values]

    def by_sender(self, table: Any) -> list[Any]:
        wanted = ((table.provider, self.providers), (table.target, self.targets), (table.address, self.addresses))
        conditions = [column.in_(values) for column, values in wanted if values]
        if self.address_part:
            conditions += [
                table.address.contains(self.address_part, autoescape=True),
                table.address != OTHER_ADDRESSES,
            ]
        return conditions


@dataclass(frozen=True)
class Calls:
    """The calls of a period: rows newest first, and the counts of all of them."""

    since: datetime
    until: datetime
    #: The counts are per hour: they start with the hour of ``since``.
    counts_since: datetime
    #: How long a call is kept: the audit log's setting.
    retention_days: int
    rows: list[dict[str, Any]]
    total: int
    verdicts: dict[str, int]
    outcomes: dict[str, int]
    #: Per provider and per target, for the choices of a filter.
    providers: dict[str, int]
    targets: dict[str, int]
    #: Per object reached (``kind:id``), with the name it was recorded under.
    reached: dict[str, tuple[str, int]]
    senders: list[dict[str, Any]]
    #: Every sender address of the period, those past the limit of ``senders`` included.
    senders_total: int
    #: Calls that should have a row of their own and have none: past the ceiling of their hour.
    left_out: int
    #: Calls counted past the counters of their hour, which a provider, target or address filter cannot place.
    not_attributed: int
    #: Calls this platform could not record at all.
    not_recorded: int


async def read_calls(
    wanted: CallFilter,
    *,
    limit: int = 50,
    offset: int = 0,
    senders: int = 100,
    sort: str = "time",
    descending: bool = True,
) -> Calls:
    """The calls *wanted* keeps, and their counts per verdict, outcome and sender address.

    A row is one call, or an hour of verified calls that were only counted
    (``count`` above one, no ``id``). The page is cut in SQL, whatever the
    period holds. Raises :class:`CallsUnavailableError` when the database does
    not answer in time.
    """
    from app.core.database import async_session

    await webhook_deliveries.flush()
    try:
        async with asyncio.timeout(_READ_TIMEOUT_SECONDS), async_session() as db:
            return await _read(db, wanted, limit, offset, senders, sort, descending)
    except Exception as exc:
        raise CallsUnavailableError(format_exception_message(exc)) from exc


async def _read(
    db: AsyncSession, wanted: CallFilter, limit: int, offset: int, senders: int, sort: str, descending: bool
) -> Calls:
    from app.api.v1.platform_settings_helpers import get_platform_settings

    stored = await get_platform_settings(db)
    retention = audit_log_retention_days(getattr(stored, "audit_log_retention_days", None))
    await db.execute(_TIMEOUTS, {"ms": str(int(_READ_TIMEOUT_SECONDS * 1000))})
    now = datetime.now(UTC)
    until = min(wanted.until or now, now)
    longest = timedelta(days=retention)
    # A call named by its id or its run is looked for in all that is kept.
    span = longest if wanted.names_a_call else timedelta(hours=24)
    # The purge runs hourly: what is past the retention is not shown before it either.
    since = max(wanted.since or until - span, now - longest)

    call, count = WebhookCall, WebhookCallCount
    of_calls: list[Any] = [call.received_at >= since, call.received_at <= until]
    of_calls += wanted.by_verdict(call) + wanted.by_sender(call) + wanted.by_reached()
    counted_calls = wanted.counted_calls()
    if wanted.call_id:
        of_calls.append(call.id == uuid.UUID(wanted.call_id))
    if wanted.run_id:
        # The second condition is the one of the partial index.
        of_calls += [call.runs.contains([uuid.UUID(wanted.run_id)]), text("runs <> '{}'")]
    of_hours = [count.hour >= _hour(since), count.hour <= until]
    of_counts = [*of_hours, count.verdict.in_(VERDICTS), count.calls > 0, *wanted.by_verdict(count)]
    placed = [*of_counts, *wanted.by_sender(count)]
    if wanted.reached:
        placed.append(counted_calls > 0)
    only_counted = [*placed, count.verdict.not_in((REFUSED, UNVERIFIED)), count.outcome.in_(COUNTED_ONLY)]

    total = int(await db.scalar(select(func.count()).select_from(call).where(*of_calls)) or 0)
    if not wanted.names_a_call:
        total += int(await db.scalar(select(func.count()).select_from(count).where(*only_counted)) or 0)
    page = _page(
        of_calls, None if wanted.names_a_call else only_counted, counted_calls, limit, offset, sort, descending
    )
    rows = [_shown(row) for row in (await db.execute(page)).mappings()]
    lost = await db.scalar(select(func.sum(count.calls)).where(*of_hours, count.verdict == NOT_RECORDED))
    facts: dict[str, Any] = {
        "since": since,
        "until": until,
        "counts_since": _hour(since),
        "retention_days": retention,
        "rows": rows,
        "total": total,
        "not_recorded": int(lost or 0) + webhook_deliveries.unwritten(),
    }
    if wanted.names_a_call:
        return Calls(**facts, **_named_counts(rows))

    calls = func.sum(counted_calls)
    # Those of the hour without a row, and no more of them than the filter keeps.
    rowless = func.sum(func.least(counted_calls, count.calls - count.kept))
    verdicts: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    left_out = 0
    per_verdict = select(count.verdict, count.outcome, calls, rowless).where(*placed)
    told: Sequence[Any] = (await db.execute(per_verdict.group_by(count.verdict, count.outcome))).all()
    for verdict, outcome, counted, without_row in told:
        verdicts[verdict] += int(counted)
        outcomes[outcome] += int(counted)
        if kind_of(verdict, outcome) is not None:
            left_out += int(without_row)

    async def _most_called(column: Any, most: int | None) -> dict[str, int]:
        query = select(column, calls).where(*placed, column != "").group_by(column)
        ranked = (await db.execute(query.order_by(calls.desc(), column).limit(most))).tuples()
        return {str(name): int(value) for name, value in ranked}

    by_sender = select(count.address, calls, *(calls.filter(count.verdict == verdict) for verdict in VERDICTS)).where(
        *placed
    )
    ranked = await db.execute(by_sender.group_by(count.address).order_by(calls.desc(), count.address).limit(senders))
    not_attributed = None
    if wanted.names_a_sender:
        together = select(func.sum(count.calls)).where(*of_counts, count.address == OTHER_ADDRESSES)
        not_attributed = await db.scalar(together)
    return Calls(
        **facts,
        verdicts={verdict: verdicts[verdict] for verdict in VERDICTS},
        outcomes={outcome: outcomes[outcome] for outcome in OUTCOMES if outcomes[outcome]},
        providers=await _most_called(count.provider, None),
        targets=await _most_called(count.target, MAX_TARGET_CHOICES),
        reached=await _most_reached(db, placed),
        senders=[
            _sender(address, int(sent), {name: int(value or 0) for name, value in zip(VERDICTS, per, strict=True)})
            for address, sent, *per in ranked
        ],
        senders_total=int(await db.scalar(select(func.count(distinct(count.address))).where(*placed)) or 0),
        left_out=max(0, left_out),
        not_attributed=int(not_attributed or 0),
    )


async def _most_reached(db: AsyncSession, placed: list[Any]) -> dict[str, tuple[str, int]]:
    """The objects the calls reached, the most called first."""
    count = WebhookCallCount
    entry = _reached_objects().lateral()
    value = entry.c.value
    key = (value["kind"].astext + ":" + value["id"].astext).label("key")
    calls = func.sum(cast(value["calls"].astext, BigInteger)).label("calls")
    query = (
        select(key, func.max(value["name"].astext), calls)
        .select_from(count)
        .join(entry, literal(True))
        .where(*placed)
        .group_by(key)
        .order_by(calls.desc(), key)
        .limit(MAX_REACHED_CHOICES)
    )
    rows: Sequence[Any] = (await db.execute(query)).all()
    return {str(name): (str(label or ""), int(number)) for name, label, number in rows}


def _page(
    of_calls: list[Any],
    only_counted: list[Any] | None,
    counted_calls: Any,
    limit: int,
    offset: int,
    sort: str,
    descending: bool,
) -> Any:
    """One page of the calls and of the hours that are only counted, in one order.

    Each side is cut to what the page can need before the two are merged, so the
    default order reads the end of an index, not the period.
    """
    call, count = WebhookCall, WebhookCallCount

    def _ordered(columns: Any) -> list[Any]:
        # Newest first within equal values of another column; the last ones make the order total.
        newest = descending or sort != "time"
        order = [columns.at.desc(), columns.id.desc()] if newest else [columns.at, columns.id]
        if sort != "time":
            column = columns[SORT_COLUMNS[sort]]
            order.insert(0, column.desc() if descending else column)
        return order + [columns[name] for name in ("verdict", "outcome", "provider", "target", "address")]

    def _side(query: Any) -> Any:
        side = query.subquery()
        return select(side).order_by(*_ordered(side.c)).limit(offset + limit).subquery()

    sides = [
        _side(
            select(
                call.id,
                call.received_at.label("at"),
                call.route,
                call.target,
                call.provider,
                call.event,
                call.address,
                call.user_agent,
                call.size,
                call.verdict,
                call.proofs,
                call.reason_code,
                call.reason,
                call.outcome,
                call.runs,
                call.method,
                call.url,
                call.reached,
                literal_column("1::bigint").label("count"),
            ).where(*of_calls)
        )
    ]
    if only_counted is not None:
        nothing = literal("", Text)
        sides.append(
            _side(
                select(
                    null().cast(UUID(as_uuid=True)).label("id"),
                    count.hour.label("at"),
                    nothing.label("route"),
                    count.target,
                    count.provider,
                    nothing.label("event"),
                    count.address,
                    nothing.label("user_agent"),
                    literal_column("NULL::bigint").label("size"),
                    count.verdict,
                    literal_column("'{}'::text[]", ARRAY(Text)).label("proofs"),
                    nothing.label("reason_code"),
                    nothing.label("reason"),
                    count.outcome,
                    literal_column("'{}'::uuid[]", ARRAY(UUID(as_uuid=True))).label("runs"),
                    nothing.label("method"),
                    nothing.label("url"),
                    count.reached,
                    counted_calls.label("count"),
                ).where(*only_counted)
            )
        )
    merged = union_all(*(select(side) for side in sides)).subquery()
    return select(merged).order_by(*_ordered(merged.c)).limit(limit).offset(offset)


def _shown(row: Mapping[Any, Any]) -> dict[str, Any]:
    """A row as it is read: ids and dates as text, an unknown address as none."""
    one = row["id"] is not None
    return {
        **row,
        "id": str(row["id"]) if one else None,
        "at": row["at"].astimezone(UTC).isoformat(),
        "address": None if row["address"] in ("", OTHER_ADDRESSES) else row["address"],
        # Counted together, past the counters of the hour: many senders and targets, none named.
        "others": row["address"] == OTHER_ADDRESSES,
        "proofs": list(row["proofs"]),
        "runs": [str(run_id) for run_id in row["runs"]],
        "count": int(row["count"]),
        "window_seconds": None if one else 3600,
    }


def _sender(address: str, total: int, verdicts: Mapping[str, int]) -> dict[str, Any]:
    return {
        "address": None if address in ("", OTHER_ADDRESSES) else address,
        # Past the counters of one hour, an address is no longer told apart.
        "others": address == OTHER_ADDRESSES,
        "total": total,
        **verdicts,
    }


def _named_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The counts of a call named by its id or its run: those of its own row."""
    verdicts = Counter(row["verdict"] for row in rows)
    outcomes = Counter(row["outcome"] for row in rows)
    by_address: dict[str, Counter[str]] = {}
    for row in rows:
        by_address.setdefault(row["address"] or "", Counter())[row["verdict"]] += 1
    return {
        "verdicts": {verdict: verdicts[verdict] for verdict in VERDICTS},
        "outcomes": dict(outcomes),
        "providers": {},
        "targets": {},
        "reached": {},
        "senders": [
            _sender(address, counter.total(), {verdict: counter[verdict] for verdict in VERDICTS})
            for address, counter in by_address.items()
        ],
        "senders_total": len(by_address),
        "left_out": 0,
        "not_attributed": 0,
    }
