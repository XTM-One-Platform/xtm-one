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

Both follow the audit log's retention (``platform_settings.audit_log_retention_days``)
and its hourly purge (``audit_retention.purge_expired_webhook_calls``). A ceiling
bounds a flood: ``WEBHOOK_CALLS_MAX_ROWS_PER_HOUR`` rows of each kind in one hour.
What is past it is counted, so the page says how many calls have no row.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Text, distinct, func, literal, literal_column, null, select, text, union_all
from sqlalchemy.dialects.postgresql import ARRAY, UUID, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.utils import format_exception_message, safe_uuid
from app.models.webhook_call import WebhookCall, WebhookCallCount
from app.services import webhook_deliveries
from app.services.audit_retention import audit_log_retention_days
from app.services.webhook_deliveries import (
    COUNTED_ONLY,
    MAX_RUNS_PER_CALL,
    OUTCOMES,
    REFUSED,
    STARTED,
    UNVERIFIED,
    VERDICTS,
    Delivery,
    LateRun,
)

#: The distinct (outcome, provider, target, address) counted in one hour and verdict; past it, the outcome alone.
MAX_COUNTERS_PER_HOUR = 500
#: The address of the counter that takes what is past the cap above.
OTHER_ADDRESSES = "*"
#: The verdict the calls the platform could not record are counted under. No call has it.
NOT_RECORDED = "not_recorded"
#: The most targets offered as filter choices, the most called first.
MAX_TARGET_CHOICES = 200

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


class _Counts:
    """What a batch adds to the counts, within the counters each hour may hold."""

    def __init__(self, stored: Iterable[Any]) -> None:
        self._names: dict[tuple[datetime, str], set[_Key]] = {}
        self._rows: Counter[tuple[datetime, str | None]] = Counter()
        self.added: dict[_Key, list[int]] = {}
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

    def call(self, key: _Key, ceiling: int) -> bool:
        """Count one call; whether it gets a row."""
        group = (key[0], kind_of(key[1], key[2]))
        kept = group[1] is not None and self._rows[group] < ceiling
        self._rows[group] += kept
        self._add(self._place(key), 1, int(kept))
        return kept

    def move(self, old: _Key, new: _Key) -> None:
        """A call that has a row changed outcome."""
        self._add(self._place(old), -1, -1)
        self._add(self._place(new), 1, 1)

    def lost(self, calls: int) -> None:
        self._add((_hour(datetime.now(UTC)), NOT_RECORDED, "", "", "", ""), calls, 0)


def _row(call: Delivery) -> dict[str, Any]:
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
    }


async def _join_run(db: AsyncSession, late: LateRun) -> tuple[_Key, _Key] | None:
    """Add a run to the row of its call; the count to move when that changes its outcome. Raises ``LookupError``."""
    call_id, run_id = safe_uuid(late.call_id), safe_uuid(late.run_id)
    call = await db.get(WebhookCall, call_id) if call_id else None
    if call is None or run_id is None:
        raise LookupError(late.call_id)
    old = _key(call)
    if run_id not in call.runs and len(call.runs) < MAX_RUNS_PER_CALL:
        call.runs = [*call.runs, run_id]
    call.outcome = STARTED
    await db.flush()
    new = _key(call)
    return (old, new) if old != new else None


async def write(batch: Iterable[Delivery | LateRun], lost: int, *, timeout: float) -> list[LateRun]:
    """Store *batch* and the number *lost* in one transaction; the late runs whose call has no row."""
    from app.core.database import async_session

    calls: dict[str, Delivery] = {}
    late_runs: list[LateRun] = []
    for entry in batch:
        if isinstance(entry, Delivery):
            calls[entry.id] = entry
        elif (call := calls.get(entry.call_id)) is not None:
            if entry.run_id not in call.runs and len(call.runs) < MAX_RUNS_PER_CALL:
                call.runs.append(entry.run_id)
            call.outcome = STARTED
        else:
            late_runs.append(entry)

    orphans: list[LateRun] = []
    async with async_session() as db:
        await db.execute(_TIMEOUTS, {"ms": str(int(timeout * 1000))})
        await db.execute(_WRITE_LOCK)
        moves = []
        for late in late_runs:
            try:
                move = await _join_run(db, late)
            except LookupError:
                orphans.append(late)
                continue
            if move is not None:
                moves.append(move)

        count = WebhookCallCount
        hours = {_hour(call.at) for call in calls.values()} | {old[0] for old, _new in moves}
        stored = await db.execute(
            select(
                count.hour, count.verdict, count.outcome, count.provider, count.target, count.address, count.kept
            ).where(count.hour.in_(hours))
        )
        counts = _Counts(stored.all())
        for old, new in moves:
            counts.move(old, new)
        ceiling = max_rows_per_hour()
        rows = [_row(call) for call in calls.values() if counts.call(_key(call), ceiling)]
        if lost:
            counts.lost(lost)
        if rows:
            await db.execute(insert(WebhookCall), rows)
        if counts.added:
            names = ("hour", "verdict", "outcome", "provider", "target", "address")
            upsert = insert(WebhookCallCount).values(
                [
                    {**dict(zip(names, key, strict=True)), "calls": added, "kept": kept}
                    for key, (added, kept) in counts.added.items()
                ]
            )
            await db.execute(
                upsert.on_conflict_do_update(
                    index_elements=names,
                    set_={"calls": count.calls + upsert.excluded.calls, "kept": count.kept + upsert.excluded.kept},
                )
            )
        await db.commit()
    return orphans


# -- reading ------------------------------------------------------------------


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
        return bool(self.providers or self.targets or self.addresses or self.address_part)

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
    of_calls += wanted.by_verdict(call) + wanted.by_sender(call)
    if wanted.call_id:
        of_calls.append(call.id == uuid.UUID(wanted.call_id))
    if wanted.run_id:
        # The second condition is the one of the partial index.
        of_calls += [call.runs.contains([uuid.UUID(wanted.run_id)]), text("runs <> '{}'")]
    of_hours = [count.hour >= _hour(since), count.hour <= until]
    of_counts = [*of_hours, count.verdict.in_(VERDICTS), count.calls > 0, *wanted.by_verdict(count)]
    placed = [*of_counts, *wanted.by_sender(count)]
    only_counted = [*placed, count.verdict.not_in((REFUSED, UNVERIFIED)), count.outcome.in_(COUNTED_ONLY)]

    total = int(await db.scalar(select(func.count()).select_from(call).where(*of_calls)) or 0)
    if not wanted.names_a_call:
        total += int(await db.scalar(select(func.count()).select_from(count).where(*only_counted)) or 0)
    page = _page(of_calls, None if wanted.names_a_call else only_counted, limit, offset, sort, descending)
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

    calls = func.sum(count.calls)
    verdicts: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    left_out = 0
    per_verdict = select(count.verdict, count.outcome, calls, func.sum(count.kept)).where(*placed)
    for verdict, outcome, counted, kept in await db.execute(per_verdict.group_by(count.verdict, count.outcome)):
        verdicts[verdict] += int(counted)
        outcomes[outcome] += int(counted)
        if kind_of(verdict, outcome) is not None:
            left_out += int(counted - kept)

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
        together = select(calls).where(*of_counts, count.address == OTHER_ADDRESSES)
        not_attributed = await db.scalar(together)
    return Calls(
        **facts,
        verdicts={verdict: verdicts[verdict] for verdict in VERDICTS},
        outcomes={outcome: outcomes[outcome] for outcome in OUTCOMES if outcomes[outcome]},
        providers=await _most_called(count.provider, None),
        targets=await _most_called(count.target, MAX_TARGET_CHOICES),
        senders=[
            _sender(address, int(sent), {name: int(value or 0) for name, value in zip(VERDICTS, per, strict=True)})
            for address, sent, *per in ranked
        ],
        senders_total=int(await db.scalar(select(func.count(distinct(count.address))).where(*placed)) or 0),
        left_out=max(0, left_out),
        not_attributed=int(not_attributed or 0),
    )


def _page(
    of_calls: list[Any], only_counted: list[Any] | None, limit: int, offset: int, sort: str, descending: bool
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
                    count.calls.label("count"),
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
        "senders": [
            _sender(address, counter.total(), {verdict: counter[verdict] for verdict in VERDICTS})
            for address, counter in by_address.items()
        ],
        "senders_total": len(by_address),
        "left_out": 0,
        "not_attributed": 0,
    }
