# SPDX-License-Identifier: Apache-2.0
"""The run state of each CTEM pass (#3059): a start marker, a heartbeat and the end outcome.

Until #3059 a pass kept, at best, its end counts (``ctem_evidence_health.last_outcome``,
``ctem_inventory_staleness.last_outcome``): no start time, no duration, no settings, and
nothing at all when a restart cut it or for the lookup retry and new-signal recheck passes.

Each pass named in :data:`PASS_NAMES` now goes through :func:`track`:

- on start, its record is written ``state: running`` with ``started_at``, the ``settings``
  it runs with (a snapshot of the profile, or the pass's constants) and its ``trigger``
  (``schedule``, ``run_ctem_pass`` or ``purge_resync``, :func:`triggered_by`); a heartbeat
  key is kept alive while it runs;
- on end, the record is rewritten with ``finished_at``, ``duration_s`` and ``state``
  ``completed``, ``skipped`` (the pass answered why it raised nothing), ``partial``
  (it stopped itself at its limit and kept what it committed, #4293) or ``failed``
  (an error, or a cancellation past its budget), and its ``outcome`` (the counts).

:func:`read` answers a ``running`` record whose heartbeat expired as ``interrupted``: its
process ended before the pass did (a restart, a lost pod), and what it did is rolled back
to its last committed batch. The latest record lives in Redis for 30 days; without Redis
nothing is kept and the reads answer ``None``.

The latest record is overwritten by each run, so each finished run is also appended to a
bounded history (#4236): a sorted set per pass scored by ``started_at``, trimmed to the
last :data:`HISTORY_MAX` runs and to :data:`KEEP_SECONDS`. A run cut by a restart has no
end: it enters the history as ``interrupted`` when the next run of the same pass starts.
:func:`history` reads a window of it, newest first.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

#: The passes whose runs are kept, as ``get_ctem_pass_outcomes`` names them.
PASS_NAMES: tuple[str, ...] = (
    "attack_surface",
    # #4703: the case sweep, the pass ``get_fleet_health`` most often reports cancelled.
    "case_sweep",
    "evidence_health",
    # #5083: the signal side of an inventory sync run (held and source recheck, left-out repositories).
    "inventory_signal_recheck",
    "inventory_staleness",
    "lookup_retry",
    "new_signal_recheck",
    # #6628: the parked signals decided again after a profile change, out of the case sweep.
    "parked_recheck",
    # #6320: the signals held for a score read nowhere, their scores read again.
    "score_recheck",
    # #6685, #6703: the signals held on a closed or accepted case before the devices were compared, read again once.
    "settled_recheck",
    "signal_inbox",
)
#: What started a pass.
TRIGGERS: tuple[str, ...] = ("schedule", "run_ctem_pass", "purge_resync")
#: The end states; ``running`` while it works, ``interrupted`` when read after its process died.
RUNNING, COMPLETED, SKIPPED, FAILED, INTERRUPTED = "running", "completed", "skipped", "failed", "interrupted"
#: #4293 reopen: a pass that stopped itself at its limit, what it committed kept (its outcome says ``stopped``).
PARTIAL = "partial"
INTERRUPTED_NOTE = "cut by a restart: its process ended mid-pass, rolled back to the last committed batch"

_KEY = "ctem:pass-run:{name}"
_ALIVE_KEY = "ctem:pass-run:{name}:alive"
_HISTORY_KEY = "ctem:pass-run:{name}:history"
#: How long a record is kept (the outcomes' own window).
KEEP_SECONDS = 30 * 24 * 3600
#: How many finished runs the history of one pass keeps.
HISTORY_MAX = 500
#: The fields of a run the history answers (the settings stay on the latest record).
HISTORY_FIELDS: tuple[str, ...] = (
    "started_at",
    "finished_at",
    "duration_s",
    "state",
    "trigger",
    "error",
    "note",
    "outcome",
)
#: The heartbeat's lifetime; refreshed every third of it while the pass runs.
HEARTBEAT_SECONDS = 60

_trigger: ContextVar[str] = ContextVar("ctem_pass_trigger", default="schedule")
#: #4524 slice 3: the monotonic time past which the running pass is cancelled for its budget (``None``: no limit).
_hard_limit: ContextVar[float | None] = ContextVar("ctem_pass_hard_limit", default=None)
#: The slack under the hard limit within which a cancellation is read as the budget's own.
HARD_LIMIT_SLACK_SECONDS = 0.5
CANCELLED_PAST_BUDGET = "cancelled past its budget; what it did not reach waits for its next due run"
CANCELLED_EARLY = (
    "cancelled before its budget (process shutdown or caller); what it did not reach waits for its next due run"
)


@contextlib.contextmanager
def hard_limit(at: float) -> Iterator[None]:
    """#4524 slice 3: the passes run inside the block are cancelled at monotonic time *at* for their budget."""
    token = _hard_limit.set(at)
    try:
        yield
    finally:
        _hard_limit.reset(token)


def cancel_error() -> str:
    """#4524 slice 3: why a pass was cancelled: past its budget only when its hard limit was reached.

    A shutdown (a rollout's SIGTERM) also cancels a running pass; it was recorded "cancelled past its
    budget" after 45 s of a 70 s limit. Without a known limit (a pass run outside the background loop)
    the cancellation is not the budget's either.
    """
    limit = _hard_limit.get()
    if limit is not None and time.monotonic() >= limit - HARD_LIMIT_SLACK_SECONDS:
        return CANCELLED_PAST_BUDGET
    return CANCELLED_EARLY


@contextlib.contextmanager
def triggered_by(trigger: str) -> Iterator[None]:
    """Mark the passes run inside the block as started by *trigger* (one of :data:`TRIGGERS`)."""
    token = _trigger.set(trigger if trigger in TRIGGERS else "schedule")
    try:
        yield
    finally:
        _trigger.reset(token)


def _now() -> datetime:
    return datetime.now(UTC)


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def _write(name: str, record: dict[str, Any]) -> None:
    try:
        await (await _redis()).set(_KEY.format(name=name), json.dumps(record, default=str), ex=KEEP_SECONDS)
    except Exception:  # no Redis: the read says the pass has no run kept
        logger.debug("CTEM pass run of %s not kept: Redis unavailable", name)


def _epoch(value: Any) -> float | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


async def _append_history(name: str, record: dict[str, Any]) -> None:
    """Add the finished *record* to pass *name*'s history, trimmed by count and age."""
    score = _epoch(record.get("started_at"))
    if score is None:
        return
    key = _HISTORY_KEY.format(name=name)
    entry = {field: record[field] for field in HISTORY_FIELDS if record.get(field) is not None}
    try:
        client = await _redis()
        await client.zadd(key, {json.dumps(entry, default=str, sort_keys=True): score})
        await client.zremrangebyscore(key, "-inf", time.time() - KEEP_SECONDS)
        await client.zremrangebyrank(key, 0, -(HISTORY_MAX + 1))
        await client.expire(key, KEEP_SECONDS)
    except Exception:  # no Redis: the history says the pass has no run kept
        logger.debug("CTEM pass run history of %s not kept: Redis unavailable", name)


async def _beat(name: str, started_at: str) -> None:
    try:
        await (await _redis()).set(_ALIVE_KEY.format(name=name), started_at, ex=HEARTBEAT_SECONDS)
    except Exception:
        logger.debug("CTEM pass heartbeat of %s not kept: Redis unavailable", name)


async def _stop_beat(name: str) -> None:
    try:
        await (await _redis()).delete(_ALIVE_KEY.format(name=name))
    except Exception:
        logger.debug("CTEM pass heartbeat of %s not cleared: Redis unavailable", name)


async def _heartbeat(name: str, started_at: str) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS / 3)
        await _beat(name, started_at)


def state_of(outcome: Any) -> str:
    """``skipped`` for an outcome that says why the pass raised nothing (``None`` or ``skipped``), ``partial``
    for one that stopped itself at its limit (``stopped``, #4293 reopen), else ``completed``."""
    if outcome is None or (isinstance(outcome, dict) and outcome.get("skipped")):
        return SKIPPED
    if isinstance(outcome, dict) and outcome.get("stopped"):
        return PARTIAL
    return COMPLETED


def _counts(outcome: Any) -> Any:
    if isinstance(outcome, dict):
        return {k: v for k, v in outcome.items() if k != "pending"}
    return outcome


async def track[T](
    name: str, settings: dict[str, Any], work: Awaitable[T], *, progress: dict[str, Any] | None = None
) -> T:
    """Run *work* as pass *name*: its start marker, heartbeat and end outcome kept; its result answered.

    An exception is kept as ``failed`` and raised again; a cancellation (past the pass budget, or at a
    shutdown) as ``interrupted`` with its reason in ``error`` (#4687), and raised again. *progress* (#6628): what the
    work keeps current of where it is, kept as the ``outcome`` of a cancelled run.
    """
    started = time.monotonic()
    previous = await read(name)
    # A run read ``interrupted`` because its process died was never finished: kept in the history now.
    # One cancelled in this process (#4687) was finished and kept at its end.
    if previous is not None and previous.get("state") == INTERRUPTED and not previous.get("finished_at"):
        await _append_history(name, previous)
    record: dict[str, Any] = {
        "pass": name,
        "state": RUNNING,
        "trigger": _trigger.get(),
        "started_at": _now().isoformat(),
        "settings": settings,
    }
    await _beat(name, record["started_at"])
    await _write(name, record)
    beat = asyncio.ensure_future(_heartbeat(name, record["started_at"]))

    async def _end(state: str, **fields: Any) -> None:
        beat.cancel()
        record.update(
            state=state,
            finished_at=_now().isoformat(),
            duration_s=round(max(0.0, time.monotonic() - started), 3),
            **fields,
        )
        await _write(name, record)
        await _append_history(name, record)
        await _stop_beat(name)

    try:
        result = await work
    except asyncio.CancelledError:
        # #4687: a cancellation (past the budget, at a shutdown) is no failure of the pass: its open batch
        # was rolled back and what it did not reach waits for its next run.
        kept = {} if progress is None else {"outcome": _counts(dict(progress))}
        await _end(INTERRUPTED, error=cancel_error(), **kept)
        raise
    except Exception as exc:
        await _end(FAILED, error=f"{type(exc).__name__}: {exc}"[:300])
        raise
    await _end(state_of(result), outcome=_counts(result))
    return result


async def read(name: str) -> dict[str, Any] | None:
    """Pass *name*'s last run as kept, a ``running`` one without heartbeat read ``interrupted``; ``None`` if none."""
    try:
        client = await _redis()
        raw = await client.get(_KEY.format(name=name))
        record = json.loads(raw) if raw else None
        if not isinstance(record, dict):
            return None
        if record.get("state") == RUNNING and not await client.get(_ALIVE_KEY.format(name=name)):
            record = {**record, "state": INTERRUPTED, "note": INTERRUPTED_NOTE}
    except Exception:
        return None
    return record


async def read_all() -> dict[str, dict[str, Any] | None]:
    """The last run of every pass of :data:`PASS_NAMES`."""
    return {name: await read(name) for name in PASS_NAMES}


async def history(
    name: str,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], bool]:
    """Pass *name*'s finished runs started in [*since*, *until*], newest first, at most *limit*.

    Answers the runs and whether the window holds more than *limit*; ``([], False)`` without Redis.
    """
    floor = time.time() - KEEP_SECONDS
    low = max(floor, since.timestamp()) if since else floor
    high: float | str = until.timestamp() if until else "+inf"
    limit = max(1, int(limit))
    try:
        raw = await (await _redis()).zrevrangebyscore(_HISTORY_KEY.format(name=name), high, low, start=0, num=limit + 1)
    except Exception:
        return [], False
    runs: list[dict[str, Any]] = []
    for item in raw or ():
        try:
            run = json.loads(item)
        except (TypeError, ValueError):
            continue
        if isinstance(run, dict):
            runs.append(run)
    return runs[:limit], len(runs) > limit


#: #4349: the decide passes whose consecutive empty runs are a fleet-health finding (``ctem_pass_stalled``).
DECIDE_PASSES: tuple[str, ...] = (
    "new_signal_recheck",
    "lookup_retry",
    "score_recheck",
    "parked_recheck",
    "settled_recheck",
)
#: #4349: how many newest runs in a row must decide nothing while rows wait for the pass to read stalled.
STALL_RUNS = 5
#: #4349: outcome keys that are not decided rows.
#: #6628: nor the rows of the parked recheck that kept the decision they had (``ctem_scope_gate_store.KEPT_DECISION``,
#: ``SCENARIOS_UNANSWERED``): they are left for its next run, like the deferred ones.
_ROWS_LEFT = ("deferred", "kept_decision", "scenarios_unanswered")
_NOT_DECIDED = frozenset(
    {*_ROWS_LEFT, "stopped", "phases", "batches", "gate_reads_pending", "failed", "skipped", "connection_lost"}
)


def decided_rows(run: dict[str, Any]) -> int:
    """#4349: the rows a finished run of a decide pass decided (its outcome's counts by state)."""
    outcome = run.get("outcome")
    if not isinstance(outcome, dict):
        return 0
    return sum(int(v) for k, v in outcome.items() if k not in _NOT_DECIDED and isinstance(v, int | float))


def _left_waiting(run: dict[str, Any]) -> bool:
    """#4349: a run that left rows for the next one: cancelled or failed, rows deferred, or its reads not ready."""
    if run.get("state") in (FAILED, INTERRUPTED):
        return True
    outcome = run.get("outcome")
    return isinstance(outcome, dict) and any(outcome.get(key) for key in (*_ROWS_LEFT, "gate_reads_pending"))


async def stalled_passes(names: tuple[str, ...] = DECIDE_PASSES, runs: int = STALL_RUNS) -> dict[str, dict[str, Any]]:
    """#4349: each decide pass whose *runs* newest runs all decided 0 rows while leaving rows waiting.

    ``{name: {runs, deferred, last_at}}``: ``deferred`` the rows the newest run left. Empty without
    Redis or with fewer than *runs* runs kept. Today only cancellations were reported, so a pass that
    ended every run ``deferred: 500`` within its grace was silent while its backlog grew.
    """
    out: dict[str, dict[str, Any]] = {}
    for name in names:
        kept, _more = await history(name, limit=runs)
        if len(kept) < runs or any(decided_rows(run) or not _left_waiting(run) for run in kept):
            continue
        outcome = kept[0].get("outcome")
        deferred = sum(int(outcome.get(key) or 0) for key in _ROWS_LEFT) if isinstance(outcome, dict) else 0
        out[name] = {"runs": len(kept), "deferred": deferred, "last_at": kept[0].get("started_at")}
    return out


# ── the settings each pass runs with ────────────────────────────────────


def attack_surface_settings(profile: Any) -> dict[str, Any]:
    surface = getattr(profile, "attack_surface", None)
    first = getattr(surface, "integration", "") or ""
    return {
        "enabled": bool(getattr(surface, "enabled", False)),
        "integrations": [i for i in (first, *(getattr(surface, "integrations", None) or ())) if i],
        "cadence_hours": getattr(surface, "cadence_hours", None),
        "stale_after_days": getattr(surface, "stale_after_days", None),
        "owned_domains": len(getattr(profile, "owned_domains", None) or ()),
        "address_ranges": len(getattr(profile, "address_ranges", None) or ()),
    }


def evidence_health_settings(settings: Any) -> dict[str, Any]:
    return {
        "enabled": getattr(settings, "enabled", None),
        "integration": getattr(settings, "integration", None) or None,
        "run_as_user_id": getattr(settings, "run_as_user_id", None) or None,
        "max_age_days": getattr(settings, "max_age_days", None),
        "cadence_hours": getattr(settings, "cadence_hours", None),
    }


def inventory_staleness_settings(profile: Any) -> dict[str, Any]:
    from app.services.ctem.assets.live_devices import DEFAULT_STALE_DAYS
    from app.services.ctem_inventory_staleness import MAX_RECORDS

    surface = getattr(profile, "attack_surface", None)
    return {
        "stale_after_days": int(getattr(surface, "stale_after_days", 0) or DEFAULT_STALE_DAYS),
        "max_records": MAX_RECORDS,
        "cadence_hours": 24,
    }


def lookup_retry_settings() -> dict[str, Any]:
    from app.services import ctem_background_passes as passes
    from app.services import ctem_scope_gate_store as store

    return {
        "batch": store.RECHECK_BATCH,
        # #6237: no attempt cap; the backoff doubles this many times, then stays at its last step.
        "backoff_steps": store.LOOKUP_BACKOFF_STEPS,
        "budget_seconds": passes.PASS_BUDGET_SECONDS,
    }


def score_recheck_settings() -> dict[str, Any]:
    """#6320: what the score recheck runs with."""
    from app.services import ctem_background_passes as passes
    from app.services import ctem_scope_gate_store as store

    return {
        "batch": store.SCORE_MISSING_RECHECK_BATCH,
        "recheck_after_hours": int(store.SCORE_MISSING_RECHECK_AFTER.total_seconds() // 3600),
        "rest_seconds": int(store.SCORE_RECHECK_REST_SECONDS),
        "budget_seconds": passes.PASS_BUDGET_SECONDS,
    }


def parked_recheck_settings() -> dict[str, Any]:
    """#6628: what the parked-signal recheck runs with."""
    from app.services import ctem_background_passes as passes
    from app.services import ctem_scope_gate_store as store

    return {
        "batch": store.RECHECK_BATCH,
        "row_seconds": store.LOOKUP_RETRY_ROW_SECONDS,
        "scenario_wait_seconds": store.PARKED_SCENARIO_WAIT_SECONDS,
        "retry_seconds": int(store.PARKED_RETRY_SECONDS),
        "rest_seconds": int(store.PARKED_REST_SECONDS),
        "budget_seconds": passes.PASS_BUDGET_SECONDS,
    }


def settled_recheck_settings() -> dict[str, Any]:
    """#6685: what the settled recheck runs with."""
    from app.services import ctem_background_passes as passes
    from app.services import ctem_settled_recheck as recheck

    return {
        "batch": recheck.READ_BATCH,
        "open_max": recheck.OPEN_MAX,
        "retry_seconds": int(recheck.RETRY_SECONDS),
        "rest_seconds": int(recheck.REST_SECONDS),
        "budget_seconds": passes.PASS_BUDGET_SECONDS,
    }


def new_signal_recheck_settings() -> dict[str, Any]:
    from app.services import ctem_background_passes as passes
    from app.services import ctem_scope_gate_store as store

    regime, reason = store.new_backlog_regime()
    return {
        "batch": store.RECHECK_NEW_BATCH,
        "grace_minutes": int(store.UNDECIDED_GRACE.total_seconds() // 60),
        "cadence_seconds": store.new_recheck_cadence(),
        "budget_seconds": store.new_recheck_budget(min(store.RECHECK_NEW_BUDGET_SECONDS, passes.PASS_BUDGET_SECONDS)),
        # #4524: the backlog the drain last counted (capped at the threshold + 1), the threshold, and
        # whether it runs on its backlog cadence.
        "backlog_rows": store.new_backlog_count(),
        "backlog_threshold": store.RECHECK_NEW_BACKLOG_ROWS,
        "backlog_high": store.new_backlog_high(),
        # #6221: the settings the pass starts on (``backlog`` or ``small``) and why: over the threshold, the last
        # pass left more rows than it decided, draining, drained, keeping up.
        "regime": regime,
        "regime_reason": reason,
    }


def case_sweep_settings() -> dict[str, Any]:
    """#4703: what the case sweep runs with: its budget and grace, the step floor, the cadence."""
    from app.services import ctem_background_passes as passes
    from app.services import ctem_case_loop as loop

    return {
        "budget_seconds": passes.PASS_BUDGET_SECONDS,
        "grace_seconds": passes.PASS_GRACE_SECONDS,
        "min_steps": 1,
        "steps": len(loop.SWEEP_STEPS),
        "cadence_seconds": loop.sweep_seconds(),
    }


def signal_inbox_settings() -> dict[str, Any]:
    """#4172: the constants the signal inbox pass drains with."""
    from app.services import ctem_background_passes as passes
    from app.services import ctem_signal_inbox as inbox

    return {
        "batch": inbox.DRAIN_BATCH,
        "record_timeout_seconds": inbox.RECORD_TIMEOUT_SECONDS,
        "attempts_max": inbox.MAX_ATTEMPTS,
        "slow_attempts_max": inbox.MAX_SLOW_ATTEMPTS,
        "claim_lease_seconds": inbox.CLAIM_LEASE_SECONDS,
        "fresh_window_seconds": inbox.FRESH_WINDOW_SECONDS,
        "fresh_share": inbox.FRESH_SHARE,
        "other_share": inbox.OTHER_SHARE,
        "retry_share": inbox.RETRY_SHARE,
        "workers": inbox.drain_workers(),
        "budget_seconds": passes.PASS_BUDGET_SECONDS,
    }


async def pass_settings(db: Any, name: str) -> dict[str, Any]:
    """The settings pass *name* would run with now, read from the primary organization's profile."""
    from app.services import ctem_evidence_health
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    if name == "lookup_retry":
        return lookup_retry_settings()
    if name == "new_signal_recheck":
        return new_signal_recheck_settings()
    if name == "score_recheck":
        return score_recheck_settings()
    if name == "parked_recheck":
        return parked_recheck_settings()
    if name == "settled_recheck":
        return settled_recheck_settings()
    if name == "signal_inbox":
        return signal_inbox_settings()
    if name == "case_sweep":
        return case_sweep_settings()
    if name == "inventory_signal_recheck":
        from app.services.inventory import sync as osync

        return {"batch": osync.RECHECK_SYNC_BATCH, "max_rounds": osync.RECHECK_MAX_ROUNDS}
    primary = await get_primary(db)
    if primary is None:
        return {}
    _row, profile = await org_context.current_profile(db, primary.id)
    if name == "attack_surface":
        return attack_surface_settings(profile)
    if name == "inventory_staleness":
        return inventory_staleness_settings(profile)
    settings = profile.evidence_health
    out = evidence_health_settings(settings)
    if not (settings.integration or "").strip():
        state, picked = ctem_evidence_health.resolve_pass(
            settings, await ctem_evidence_health.connected_integration_ids(db)
        )
        out.update(integration=picked or None, resolved=state)
    return out


__all__ = [
    "COMPLETED",
    "FAILED",
    "INTERRUPTED",
    "PARTIAL",
    "PASS_NAMES",
    "RUNNING",
    "SKIPPED",
    "TRIGGERS",
    "case_sweep_settings",
    "pass_settings",
    "read",
    "read_all",
    "stalled_passes",
    "state_of",
    "track",
    "triggered_by",
]
