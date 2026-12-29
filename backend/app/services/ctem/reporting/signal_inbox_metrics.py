# SPDX-License-Identifier: Apache-2.0

"""What waits in the CTEM signal inbox, how fast it drains, and which source floods it (#4281).

Read only: nothing here claims, reorders, settles or deletes a delivery. The inbox
(``services/ctem/signals/signal_inbox.py``) only exposed its total depth; an operator facing a
backlog of a million deliveries could not tell a catch-up from a flood without a database
query run by hand.

- :func:`composition`: the waiting deliveries grouped by provider, integration (with its
  name), event key, attempts and age bucket, the oldest and newest per group, the total.
- :func:`head`: the first deliveries of the drain's claim order (fewest attempts, then the
  oldest), without their payload.
- :func:`rates`: accepted per minute (counted by :func:`note_accepted`, called by the
  signal-source webhook right after ``ctem_signal_inbox.accept``) and settled per minute (the signal inbox pass's run
  history), the estimated time to drain and the reason the last pass stopped short.
- :func:`summary`: the reading ``get_ctem_pass_outcomes`` answers beside the depth.
- :func:`refresh_oldest_age`: the oldest-age gauge, set on every inbox pass (0 once drained).
- :func:`note_settled` and :func:`check_baseline`: the Prometheus counters of a pass, and one
  warning per source whose last hour runs past its 7-day hourly median times
  :data:`BASELINE_MULTIPLE` (once per source per episode).
"""

from __future__ import annotations

import logging
import statistics
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from prometheus_client import Counter, Gauge

logger = logging.getLogger(__name__)

#: The dimensions :func:`composition` groups by.
DIMENSIONS: tuple[str, ...] = ("provider", "integration_id", "event_key", "attempts", "age")
#: The age buckets, upper bound in seconds (the last one is open).
AGE_BUCKETS: tuple[tuple[str, float], ...] = (
    ("lt_15m", 900.0),
    ("lt_1h", 3600.0),
    ("lt_6h", 6 * 3600.0),
    ("lt_24h", 24 * 3600.0),
    ("lt_7d", 7 * 24 * 3600.0),
    ("ge_7d", float("inf")),
)
#: The rows a composition answers at most, and the head sample's ceiling.
ROWS_MAX = 200
HEAD_MAX = 50
#: The windows a rate is answered over, in minutes.
RATE_WINDOWS: tuple[int, ...] = (15, 60)
#: A source's last hour against its trailing hourly median: alert past this multiple ...
BASELINE_MULTIPLE = 10.0
#: ... and only past this many deliveries in the hour (a quiet source going from 1 to 12 is no flood).
BASELINE_FLOOR = 1000
#: Hours of history the baseline reads, and how long a counter bucket is kept.
BASELINE_HOURS = 7 * 24
_MINUTE_KEY = "ctem:inbox:accepted:m:{minute}"
_HOUR_KEY = "ctem:inbox:accepted:h:{hour}"
_ALERT_KEY = "ctem:inbox:baseline-alert:{source}"
_MINUTE_TTL = 2 * 3600
#: The last full hour :func:`check_baseline` read: one read of the history per hour, never one per tick.
_last_checked_hour: int | None = None
_HOUR_TTL = (BASELINE_HOURS + 24) * 3600

ACCEPTED_TOTAL = Counter(
    "xtmone_ctem_signal_inbox_accepted",
    "Verified signal source deliveries written to the inbox, by provider (#4281)",
    ["provider"],
)
SETTLED_TOTAL = Counter(
    "xtmone_ctem_signal_inbox_settled",
    "Signal inbox deliveries handled by the drain passes, by outcome (#4281)",
    ["outcome"],
)
OLDEST_AGE_GAUGE = Gauge(
    "xtmone_ctem_signal_inbox_oldest_age_seconds",
    "Age of the oldest delivery waiting in the signal inbox (#4281)",
)
#: The drain's outcomes counted as settled (a retry or a deferral leaves the row waiting).
SETTLED_OUTCOMES: tuple[str, ...] = ("recorded", "recorded_noop", "coalesced", "dropped", "dead_lettered")


def source_key(provider: str, integration_id: str, event_key: str) -> str:
    """The key one source's volume is counted under: provider, integration and event key."""
    return f"{provider}|{integration_id}|{(event_key or '')[:200]}"


def age_bucket(seconds: float) -> str:
    """The :data:`AGE_BUCKETS` name of an age in seconds. Pure."""
    for name, bound in AGE_BUCKETS:
        if seconds < bound:
            return name
    return AGE_BUCKETS[-1][0]


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def note_accepted(provider: str, integration_id: str, event_key: str, *, now: float | None = None) -> None:
    """Count one accepted delivery: the Prometheus counter, its minute and its source's hour. Never raises."""
    ACCEPTED_TOTAL.labels(provider=provider or "unknown").inc()
    at = time.time() if now is None else now
    minute, hour = int(at // 60), int(at // 3600)
    try:
        pipe = (await _redis()).pipeline()
        pipe.incr(_MINUTE_KEY.format(minute=minute))
        pipe.expire(_MINUTE_KEY.format(minute=minute), _MINUTE_TTL)
        pipe.hincrby(_HOUR_KEY.format(hour=hour), source_key(provider, integration_id, event_key), 1)
        pipe.expire(_HOUR_KEY.format(hour=hour), _HOUR_TTL)
        await pipe.execute()
    except Exception:
        logger.debug("CTEM signal inbox: accepted delivery not counted (Redis unavailable)", exc_info=True)


def note_settled(totals: dict[str, int]) -> None:
    """Add one pass's counts to the settled counter, by outcome (retries and deferrals included)."""
    for outcome, value in (totals or {}).items():
        if isinstance(value, int) and value > 0:
            SETTLED_TOTAL.labels(outcome=outcome).inc(value)


def _age_case(now: datetime) -> Any:
    from sqlalchemy import case

    from app.models.ctem_signal_inbox import CtemSignalInbox

    whens = [
        (CtemSignalInbox.created_at > now - timedelta(seconds=bound), name)
        for name, bound in AGE_BUCKETS
        if bound != float("inf")
    ]
    return case(*whens, else_=AGE_BUCKETS[-1][0])


def _waiting(row: Any) -> Any:
    """The rows still waiting for the drain: dead-lettered ones apart, the predicate of the depth gauge (#4499)."""
    return row.dead_lettered_at.is_(None)


async def composition(
    db: Any, group_by: list[str] | tuple[str, ...], *, limit: int = ROWS_MAX, now: datetime | None = None
) -> dict[str, Any]:
    """The waiting deliveries counted per combination of *group_by* (:data:`DIMENSIONS`), no payload.

    Each row carries its count and the oldest and newest ``created_at``; rows sorted by count, the
    largest first, at most *limit* (``truncated`` says more were left out). ``total`` counts every
    waiting row. Dead-lettered rows are left out, as ``ctem_signal_inbox.depth`` leaves them (#4499).
    """
    from sqlalchemy import func, select

    from app.models.ctem_signal_inbox import CtemSignalInbox

    dimensions = list(dict.fromkeys(group_by or ()))
    unknown = [d for d in dimensions if d not in DIMENSIONS]
    if unknown or not dimensions:
        raise ValueError(f"group_by takes one or more of: {', '.join(DIMENSIONS)}")
    at = now or datetime.now(UTC)
    columns = {
        "provider": CtemSignalInbox.provider,
        "integration_id": CtemSignalInbox.integration_id,
        "event_key": CtemSignalInbox.event_key,
        "attempts": CtemSignalInbox.attempts,
        "age": _age_case(at),
    }
    chosen = [columns[d] for d in dimensions]
    bound = min(max(int(limit or ROWS_MAX), 1), ROWS_MAX)
    statement = (
        select(*chosen, func.count(), func.min(CtemSignalInbox.created_at), func.max(CtemSignalInbox.created_at))
        .where(_waiting(CtemSignalInbox))
        .group_by(*chosen)
        .order_by(func.count().desc())
        .limit(bound + 1)
    )
    rows: list[dict[str, Any]] = []
    for record in (await db.execute(statement)).all():
        *values, number, oldest, newest = record
        rows.append(
            {
                **dict(zip(dimensions, values, strict=True)),
                "count": int(number),
                "oldest": _iso(oldest),
                "newest": _iso(newest),
            }
        )
    truncated = len(rows) > bound
    rows = rows[:bound]
    total, oldest_at = (
        await db.execute(
            select(func.count(), func.min(CtemSignalInbox.created_at))
            .select_from(CtemSignalInbox)
            .where(_waiting(CtemSignalInbox))
        )
    ).one()
    if "integration_id" in dimensions:
        names = await _integration_names(db, {str(r["integration_id"]) for r in rows})
        for row in rows:
            row["integration_name"] = names.get(str(row["integration_id"]))
    oldest_age = _age_seconds(oldest_at, at)
    OLDEST_AGE_GAUGE.set(oldest_age or 0.0)
    return {
        "group_by": dimensions,
        "total": int(total or 0),
        "oldest_age_seconds": oldest_age,
        "rows": rows,
        "truncated": truncated,
    }


async def head(db: Any, limit: int = 20, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """The first deliveries of the drain's claim order (fewest attempts, then the oldest), no payload.

    Dead-lettered rows are left out: the drain never claims them (#4499).
    """
    from sqlalchemy import select

    from app.models.ctem_signal_inbox import CtemSignalInbox

    at = now or datetime.now(UTC)
    bound = min(max(int(limit or 20), 1), HEAD_MAX)
    statement = (
        select(
            CtemSignalInbox.id,
            CtemSignalInbox.provider,
            CtemSignalInbox.integration_id,
            CtemSignalInbox.event_key,
            CtemSignalInbox.attempts,
            CtemSignalInbox.created_at,
        )
        .where(_waiting(CtemSignalInbox))
        .order_by(CtemSignalInbox.attempts, CtemSignalInbox.created_at)
        .limit(bound)
    )
    return [
        {
            "id": str(row_id),
            "provider": provider,
            "integration_id": integration_id,
            "event_key": event_key,
            "attempts": int(attempts or 0),
            "created_at": _iso(created_at),
            "age_seconds": _age_seconds(created_at, at),
        }
        for row_id, provider, integration_id, event_key, attempts, created_at in (await db.execute(statement)).all()
    ]


async def accepted_per_minute(window_minutes: int, *, now: float | None = None) -> float | None:
    """Deliveries accepted per minute over the last *window_minutes* full minutes; ``None`` without Redis."""
    at = time.time() if now is None else now
    current = int(at // 60)
    keys = [_MINUTE_KEY.format(minute=m) for m in range(current - window_minutes, current)]
    try:
        values = await (await _redis()).mget(keys)
    except Exception:
        return None
    return round(sum(int(v or 0) for v in values) / max(1, window_minutes), 2)


async def settled_per_minute(window_minutes: int) -> float | None:
    """Deliveries the signal inbox pass settled per minute over the window, from its run history."""
    from app.services.ctem.core import pass_records

    since = datetime.now(UTC) - timedelta(minutes=window_minutes)
    runs, _more = await pass_records.history("signal_inbox", since, None, pass_records.HISTORY_MAX)
    if not runs:
        return None
    settled = 0
    for run in runs:
        outcome = run.get("outcome") if isinstance(run, dict) else None
        if isinstance(outcome, dict):
            settled += sum(int(outcome.get(k) or 0) for k in SETTLED_OUTCOMES)
    return round(settled / max(1, window_minutes), 2)


def deferral_reason(last_run: dict[str, Any] | None, depth: int | None) -> str | None:
    """Why the last signal inbox pass left deliveries waiting, from its kept run; ``None`` when none did. Pure."""
    from app.services.ctem.scoping import gate_reads

    if not depth:
        return None
    if not isinstance(last_run, dict):
        return "no_run_kept"
    state = last_run.get("state")
    if state == "running":
        # #4727: a pass in flight has no outcome yet; read it as recording nothing would be false.
        return "pass_running"
    if state in ("failed", "interrupted"):
        return f"pass_{state}"
    kept = last_run.get("outcome")
    outcome: dict[str, Any] = kept if isinstance(kept, dict) else {}
    if int(outcome.get("deferred") or 0):
        return "pass_budget_reached"
    if not any(int(outcome.get(k) or 0) for k in (*SETTLED_OUTCOMES, "retried")):
        task = getattr(gate_reads, "_prepare_task", None)
        if task is not None and not task.done():
            return "gate_reads_building"
        return "nothing_recorded"
    if int(outcome.get("retried") or 0) and not any(int(outcome.get(k) or 0) for k in SETTLED_OUTCOMES):
        return "only_retries"
    return "batch_limit"


async def settled_run(last_run: dict[str, Any] | None) -> dict[str, Any] | None:
    """The run the deferral reason is read on: *last_run*, or while it is still running the newest finished one.

    #4727: the inbox drains pass after pass (#4707), so the kept record is in flight most of the time and
    carries no outcome; the newest run of the history (finished runs only) does. Without one kept, the
    running record itself is answered (read ``pass_running``).
    """
    from app.services.ctem.core import pass_records

    if not isinstance(last_run, dict) or last_run.get("state") != pass_records.RUNNING:
        return last_run
    runs, _more = await pass_records.history("signal_inbox", None, None, 1)
    finished = runs[0] if runs else None
    return finished if isinstance(finished, dict) else last_run


async def rates(depth: int | None, last_run: dict[str, Any] | None) -> dict[str, Any]:
    """Accepted and settled per minute over :data:`RATE_WINDOWS`, the estimated drain time and the deferral reason."""
    answer: dict[str, Any] = {}
    for window in RATE_WINDOWS:
        answer[f"accepted_per_minute_{window}m"] = await accepted_per_minute(window)
        answer[f"settled_per_minute_{window}m"] = await settled_per_minute(window)
    answer["drain_eta_minutes"] = drain_eta_minutes(depth, *current_rates(answer))
    answer["deferral_reason"] = deferral_reason(await settled_run(last_run), depth)
    return answer


def current_rates(answer: Mapping[str, Any]) -> tuple[float | None, float | None]:
    """#5235: the settled and accepted rates the drain estimate follows: the shortest window that has a settled rate.

    The 60-minute rates lagged a burst by up to an hour (the estimate said "never drains" long after the
    drain had caught up, or the reverse); the 15-minute window follows the current pace, and the 60-minute
    one answers only when no pass of the last 15 minutes was kept. Pure.
    """
    for window in sorted(RATE_WINDOWS):
        settled = answer.get(f"settled_per_minute_{window}m")
        if settled is not None:
            return settled, answer.get(f"accepted_per_minute_{window}m")
    return None, None


def drain_eta_minutes(depth: int | None, settled: float | None, accepted: float | None) -> float | None:
    """Minutes to drain *depth* at the net rate settled minus accepted; ``None`` when it never drains. Pure."""
    if depth is None or settled is None:
        return None
    if depth == 0:
        return 0.0
    net = settled - (accepted or 0.0)
    if net <= 0:
        return None
    return round(depth / net, 1)


async def summary(depth: int | None) -> dict[str, Any]:
    """The inbox reading ``get_ctem_pass_outcomes`` answers beside the depth (#4281); never raises."""
    from app.core.database import intake_session
    from app.services.ctem.core import pass_records

    answer: dict[str, Any] = {"depth": depth}
    if depth == 0:
        OLDEST_AGE_GAUGE.set(0.0)
    if not depth:
        # Empty or unreadable: no composition to read, and no rate worth reading without a backlog.
        return answer
    try:
        async with intake_session() as db:
            read = await composition(db, ["provider", "event_key"], limit=10)
        answer.update(oldest_age_seconds=read["oldest_age_seconds"], top=read["rows"], truncated=read["truncated"])
    except Exception:
        logger.debug("CTEM signal inbox composition not read", exc_info=True)
        answer["top"] = None
    try:
        answer.update(await rates(depth, await pass_records.read("signal_inbox")))
    except Exception:
        logger.debug("CTEM signal inbox rates not read", exc_info=True)
    return answer


async def refresh_oldest_age(*, now: datetime | None = None) -> float | None:
    """Set :data:`OLDEST_AGE_GAUGE` from the live inbox, 0 when it is empty; called on every inbox pass.

    One ``min(created_at)`` read on the intake engine (the column is indexed), so the series follows
    the backlog between admin reads and drops to 0 once it drains. Dead-lettered rows are left out, the
    predicate of the depth gauge, so a dead letter never ages the gauge (#4499). Answers the age,
    ``None`` when the database cannot be read (the gauge is then left as it was); never raises.
    """
    from sqlalchemy import func, select

    from app.core.database import intake_session
    from app.models.ctem_signal_inbox import CtemSignalInbox

    try:
        async with intake_session() as db:
            oldest_at = (
                await db.execute(select(func.min(CtemSignalInbox.created_at)).where(_waiting(CtemSignalInbox)))
            ).scalar_one_or_none()
    except Exception:
        logger.debug("CTEM signal inbox: oldest age not read", exc_info=True)
        return None
    age = _age_seconds(oldest_at, now or datetime.now(UTC)) or 0.0
    OLDEST_AGE_GAUGE.set(age)
    return age


async def check_baseline(*, now: float | None = None) -> list[dict[str, Any]]:
    """Warn once per source whose last full hour runs past its trailing hourly median (#4281).

    The median is read over the :data:`BASELINE_HOURS` hours before it, the hours a source sent
    nothing counted as zero. A source past :data:`BASELINE_MULTIPLE` times the median and over
    :data:`BASELINE_FLOOR` raises one log line, then none until an hour back under the threshold
    ends the episode. Answers the sources alerted now; ``[]`` without Redis.
    """
    global _last_checked_hour
    at = time.time() if now is None else now
    last = int(at // 3600) - 1
    if last == _last_checked_hour:
        return []
    _last_checked_hour = last
    try:
        client = await _redis()
        current = await client.hgetall(_HOUR_KEY.format(hour=last))
        if not current:
            return []
        pipe = client.pipeline()
        for hour in range(last - BASELINE_HOURS, last):
            pipe.hgetall(_HOUR_KEY.format(hour=hour))
        history = await pipe.execute()
    except Exception:
        return []
    alerted: list[dict[str, Any]] = []
    for raw_source, raw_count in current.items():
        source = raw_source.decode() if isinstance(raw_source, bytes) else str(raw_source)
        count = int(raw_count or 0)
        past = [int((h or {}).get(raw_source) or (h or {}).get(source) or 0) for h in history]
        median = statistics.median(past) if past else 0.0
        over = count >= BASELINE_FLOOR and count > BASELINE_MULTIPLE * max(median, 1.0)
        key = _ALERT_KEY.format(source=source)
        try:
            if not over:
                await client.delete(key)
                continue
            if not await client.set(key, "1", nx=True, ex=_HOUR_TTL):
                continue
        except Exception:
            logger.debug("CTEM signal inbox: baseline episode of %s not read", source, exc_info=True)
            continue
        ratio = round(count / max(median, 1.0), 1)
        logger.warning(
            "CTEM signal inbox: source %s accepted %d deliveries in the last hour, %.1fx its 7-day hourly median %.1f",
            source,
            count,
            ratio,
            median,
        )
        alerted.append({"source": source, "count": count, "median": median, "ratio": ratio})
    return alerted


async def _integration_names(db: Any, ids: set[str]) -> dict[str, str]:
    import uuid

    from sqlalchemy import select

    from app.models.integration import Integration

    wanted = []
    for value in ids:
        try:
            wanted.append(uuid.UUID(value))
        except (TypeError, ValueError):
            continue
    if not wanted:
        return {}
    try:
        rows = (await db.execute(select(Integration.id, Integration.name).where(Integration.id.in_(wanted)))).all()
    except Exception:
        return {}
    return {str(row_id): name for row_id, name in rows}


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    return None


def _age_seconds(value: Any, now: datetime) -> float | None:
    if not isinstance(value, datetime):
        return None
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    return round(max(0.0, (now - moment).total_seconds()), 1)


__all__ = [
    "AGE_BUCKETS",
    "BASELINE_FLOOR",
    "BASELINE_MULTIPLE",
    "DIMENSIONS",
    "age_bucket",
    "check_baseline",
    "composition",
    "current_rates",
    "deferral_reason",
    "drain_eta_minutes",
    "head",
    "note_accepted",
    "note_settled",
    "rates",
    "refresh_oldest_age",
    "source_key",
    "summary",
]
