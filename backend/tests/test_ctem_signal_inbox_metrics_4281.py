# SPDX-License-Identifier: Apache-2.0

"""#4281: the CTEM signal inbox says what waits, how fast it drains and which source floods it.

No DB: the inbox session answers the grouped rows a composition asks for, and Redis is a double.
Nothing here writes, claims or deletes a delivery: every read is read only.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.core import pass_records
from app.services.ctem.reporting import signal_inbox_metrics as metrics
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.signals import signals as ctem_signals

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


class _Redis:
    """The Redis commands the metrics use: counters, hashes, keys with NX and a pipeline."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def pipeline(self) -> _Pipe:
        return _Pipe(self)

    async def mget(self, keys: list[str]) -> list[Any]:
        return [self.values.get(k) for k in keys]

    async def hgetall(self, key: str) -> dict[str, Any]:
        return dict(self.values.get(key) or {})

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)


class _Pipe:
    def __init__(self, redis: _Redis) -> None:
        self.redis = redis
        self.ops: list[tuple[Any, ...]] = []

    def incr(self, key: str) -> None:
        self.ops.append(("incr", key))

    def expire(self, key: str, _ttl: int) -> None:
        self.ops.append(("expire", key))

    def hincrby(self, key: str, field: str, amount: int) -> None:
        self.ops.append(("hincrby", key, field, amount))

    def hgetall(self, key: str) -> None:
        self.ops.append(("hgetall", key))

    async def execute(self) -> list[Any]:
        out: list[Any] = []
        for op in self.ops:
            if op[0] == "incr":
                self.redis.values[op[1]] = int(self.redis.values.get(op[1]) or 0) + 1
                out.append(self.redis.values[op[1]])
            elif op[0] == "hincrby":
                bucket = self.redis.values.setdefault(op[1], {})
                bucket[op[2]] = int(bucket.get(op[2]) or 0) + op[3]
                out.append(bucket[op[2]])
            elif op[0] == "hgetall":
                out.append(dict(self.redis.values.get(op[1]) or {}))
            else:
                out.append(True)
        return out


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    client = _Redis()

    async def _client() -> _Redis:
        return client

    monkeypatch.setattr(metrics, "_redis", _client)
    monkeypatch.setattr(metrics, "_last_checked_hour", None)
    return client


# The seeded inbox: two integrations, three event keys, varied ages and attempts.
INTEGRATION_A, INTEGRATION_B = str(uuid.uuid4()), str(uuid.uuid4())
SEED: list[tuple[str, str, str, int, datetime]] = [
    ("opencti", INTEGRATION_A, "update", 0, NOW - timedelta(minutes=5)),
    ("opencti", INTEGRATION_A, "update", 1, NOW - timedelta(hours=2)),
    ("opencti", INTEGRATION_A, "create", 0, NOW - timedelta(days=2)),
    ("openaev", INTEGRATION_B, "finding", 3, NOW - timedelta(minutes=30)),
    ("openaev", INTEGRATION_B, "finding", 0, NOW - timedelta(days=9)),
]


def _sql(statement: Any, *, literal: bool = False) -> str:
    kwargs: dict[str, Any] = {"literal_binds": True} if literal else {}
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs=kwargs))  # type: ignore[no-untyped-call]


def _group(dimensions: list[str]) -> list[tuple[Any, ...]]:
    """What the GROUP BY of the composition answers on :data:`SEED`, largest first."""
    groups: dict[tuple[Any, ...], list[datetime]] = {}
    for provider, integration, event_key, attempts, created in SEED:
        values = {
            "provider": provider,
            "integration_id": integration,
            "event_key": event_key,
            "attempts": attempts,
            "age": metrics.age_bucket((NOW - created).total_seconds()),
        }
        groups.setdefault(tuple(values[d] for d in dimensions), []).append(created)
    rows = [(*key, len(at), min(at), max(at)) for key, at in groups.items()]
    return sorted(rows, key=lambda r: -r[len(dimensions)])


class _Db:
    """The inbox session: the grouped rows, then the total and the oldest; the integration names."""

    def __init__(self, dimensions: list[str]) -> None:
        self.dimensions = dimensions
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        sql = _sql(statement)
        if "FROM integrations" in sql:
            names = [(uuid.UUID(INTEGRATION_A), "OpenCTI prod"), (uuid.UUID(INTEGRATION_B), "OpenAEV")]
            return SimpleNamespace(all=lambda: names)
        if "GROUP BY" in sql:
            grouped = _group(self.dimensions)
            return SimpleNamespace(all=lambda: grouped)
        if "ORDER BY ctem_signal_inbox.attempts" in sql:
            limit = statement._limit_clause.value
            ordered = sorted(SEED, key=lambda r: (r[3], r[4]))[:limit]
            head = [(uuid.uuid4(), p, i, e, a, c) for p, i, e, a, c in ordered]
            return SimpleNamespace(all=lambda: head)
        return SimpleNamespace(one=lambda: (len(SEED), min(r[4] for r in SEED)))


async def test_the_composition_counts_each_group_with_its_oldest_and_newest() -> None:
    dims = ["integration_id", "event_key"]
    answer = await metrics.composition(_Db(dims), dims, now=NOW)
    assert answer["total"] == len(SEED) == sum(r["count"] for r in answer["rows"])
    by_key = {(r["integration_id"], r["event_key"]): r for r in answer["rows"]}
    update = by_key[(INTEGRATION_A, "update")]
    assert update["count"] == 2 and update["integration_name"] == "OpenCTI prod"
    assert update["oldest"] == (NOW - timedelta(hours=2)).isoformat()
    assert update["newest"] == (NOW - timedelta(minutes=5)).isoformat()
    assert by_key[(INTEGRATION_B, "finding")]["count"] == 2
    assert by_key[(INTEGRATION_A, "create")]["count"] == 1
    assert answer["oldest_age_seconds"] == 9 * 24 * 3600
    assert answer["truncated"] is False


async def test_the_composition_groups_by_age_bucket_and_attempts() -> None:
    dims = ["age", "attempts"]
    db = _Db(dims)
    answer = await metrics.composition(db, dims, now=NOW)
    keys = {(r["age"], r["attempts"]): r["count"] for r in answer["rows"]}
    assert keys == {("lt_15m", 0): 1, ("lt_6h", 1): 1, ("lt_7d", 0): 1, ("lt_1h", 3): 1, ("ge_7d", 0): 1}
    sql = _sql(db.statements[0])
    assert "payload" not in sql and "CASE WHEN" in sql and "GROUP BY" in sql


async def test_an_unknown_dimension_is_refused_before_any_read() -> None:
    db = _Db([])
    with pytest.raises(ValueError, match="group_by takes one or more of"):
        await metrics.composition(db, ["payload"])
    assert db.statements == []


async def test_the_head_follows_the_claim_order_without_payload() -> None:
    db = _Db([])
    rows = await metrics.head(db, 3, now=NOW)
    assert len(rows) == 3
    order = [(r["attempts"], r["created_at"]) for r in rows]
    assert order == sorted(order) and rows[0]["age_seconds"] == 9 * 24 * 3600
    assert all("payload" not in r for r in rows)
    sql = _sql(db.statements[0])
    assert "payload" not in sql and "LIMIT" in sql
    assert "ORDER BY ctem_signal_inbox.attempts, ctem_signal_inbox.created_at" in sql


async def test_accepted_deliveries_feed_the_rate_and_the_source_hour(redis: _Redis) -> None:
    at = NOW.timestamp()
    for _ in range(30):
        await metrics.note_accepted("opencti", INTEGRATION_A, "update", now=at - 120)
    assert await metrics.accepted_per_minute(15, now=at) == 2.0
    hour = redis.values[f"ctem:inbox:accepted:h:{int((at - 120) // 3600)}"]
    assert hour == {metrics.source_key("opencti", INTEGRATION_A, "update"): 30}


async def test_note_accepted_never_raises_without_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down() -> Any:
        raise ConnectionError("no Redis")

    monkeypatch.setattr(metrics, "_redis", _down)
    before = metrics.ACCEPTED_TOTAL.labels(provider="openaev")._value.get()
    await metrics.note_accepted("openaev", INTEGRATION_B, "finding")
    assert metrics.ACCEPTED_TOTAL.labels(provider="openaev")._value.get() == before + 1
    assert await metrics.accepted_per_minute(15) is None


def test_the_settled_counter_adds_each_outcome_of_a_pass() -> None:
    before = {o: metrics.SETTLED_TOTAL.labels(outcome=o)._value.get() for o in ("recorded", "coalesced", "deferred")}
    metrics.note_settled({"recorded": 7, "coalesced": 3, "dropped": 0, "deferred": 190})
    assert metrics.SETTLED_TOTAL.labels(outcome="recorded")._value.get() == before["recorded"] + 7
    assert metrics.SETTLED_TOTAL.labels(outcome="coalesced")._value.get() == before["coalesced"] + 3
    assert metrics.SETTLED_TOTAL.labels(outcome="deferred")._value.get() == before["deferred"] + 190


async def test_settled_per_minute_reads_the_pass_history(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _history(name: str, since: Any, until: Any, limit: int) -> tuple[list[dict[str, Any]], bool]:
        assert name == "signal_inbox"
        runs = [
            {"outcome": {"recorded": 100, "coalesced": 50, "retried": 9, "deferred": 40}},
            {"outcome": {"recorded": 0, "dropped": 1, "deferred": 199}},
        ]
        return runs, False

    monkeypatch.setattr(pass_records, "history", _history)
    assert await metrics.settled_per_minute(15) == round(151 / 15, 2)


def test_the_drain_estimate_is_the_depth_over_the_net_rate() -> None:
    assert metrics.drain_eta_minutes(1_000, 20.0, 10.0) == 100.0
    assert metrics.drain_eta_minutes(1_000, 10.0, 10.0) is None  # never drains
    assert metrics.drain_eta_minutes(0, 0.0, 0.0) == 0.0
    assert metrics.drain_eta_minutes(None, 5.0, 0.0) is None


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        (None, "no_run_kept"),
        ({"state": "failed"}, "pass_failed"),
        ({"state": "completed", "outcome": {"recorded": 0, "retried": 1, "deferred": 199}}, "pass_budget_reached"),
        ({"state": "completed", "outcome": {"recorded": 0, "retried": 0, "deferred": 0}}, "nothing_recorded"),
        ({"state": "completed", "outcome": {"recorded": 0, "retried": 4, "deferred": 0}}, "only_retries"),
        ({"state": "completed", "outcome": {"recorded": 200, "deferred": 0}}, "batch_limit"),
        ({"state": "running", "started_at": NOW.isoformat()}, "pass_running"),
    ],
)
def test_the_deferral_reason_reads_the_last_pass(run: Any, reason: str) -> None:
    assert metrics.deferral_reason(run, 1_161_341) == reason
    assert metrics.deferral_reason(run, 0) is None


async def test_a_pass_in_flight_reads_the_reason_of_the_last_finished_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4727: while a pass runs, the reason is read on the newest finished run, never ``nothing_recorded``."""
    finished = {"state": "partial", "outcome": {"recorded": 45, "deferred": 20}}
    asked: list[tuple[Any, ...]] = []

    async def _history(*args: Any) -> tuple[list[dict[str, Any]], bool]:
        asked.append(args)
        return ([finished], True) if args[0] == "signal_inbox" else ([], False)

    async def _rate(*_a: Any) -> None:
        return None

    monkeypatch.setattr(pass_records, "history", _history)
    monkeypatch.setattr(metrics, "accepted_per_minute", _rate)
    monkeypatch.setattr(metrics, "settled_per_minute", _rate)
    running = {"state": "running", "started_at": NOW.isoformat()}
    assert await metrics.settled_run(running) == finished
    assert (await metrics.rates(1_000, running))["deferral_reason"] == "pass_budget_reached"
    assert asked[0] == ("signal_inbox", None, None, 1)
    # A finished record is read as it is, without a history read.
    asked.clear()
    assert await metrics.settled_run(finished) is finished
    assert asked == []


async def test_a_pass_in_flight_with_no_finished_run_kept_reads_running(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _history(*_a: Any) -> tuple[list[Any], bool]:
        return [], False

    monkeypatch.setattr(pass_records, "history", _history)
    running = {"state": "running", "started_at": NOW.isoformat()}
    assert await metrics.settled_run(running) is running
    assert metrics.deferral_reason(await metrics.settled_run(running), 1_000) == "pass_running"


def _seed_hours(redis: _Redis, source: str, last: int, current: int, steady: int) -> None:
    for hour in range(last - metrics.BASELINE_HOURS, last):
        redis.values[f"ctem:inbox:accepted:h:{hour}"] = {source: steady}
    redis.values[f"ctem:inbox:accepted:h:{last}"] = {source: current}


async def test_a_flooding_source_alerts_once_per_episode(redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    at = NOW.timestamp()
    last = int(at // 3600) - 1
    flood = metrics.source_key("opencti", INTEGRATION_A, "update")
    _seed_hours(redis, flood, last, 50_000, 100)
    alerts = await metrics.check_baseline(now=at)
    assert [(a["source"], a["ratio"]) for a in alerts] == [(flood, 500.0)]
    # Same hour again: no second read, no second line.
    assert await metrics.check_baseline(now=at) == []
    # Next hour still flooding: the episode goes on, no new line.
    redis.values[f"ctem:inbox:accepted:h:{last + 1}"] = {flood: 60_000}
    assert await metrics.check_baseline(now=at + 3600) == []
    # Back under the threshold: the episode ends, a later flood alerts again.
    redis.values[f"ctem:inbox:accepted:h:{last + 2}"] = {flood: 90}
    assert await metrics.check_baseline(now=at + 7200) == []
    redis.values[f"ctem:inbox:accepted:h:{last + 3}"] = {flood: 40_000}
    assert len(await metrics.check_baseline(now=at + 3 * 3600)) == 1


async def test_a_steady_or_small_source_never_alerts(redis: _Redis) -> None:
    at = NOW.timestamp()
    last = int(at // 3600) - 1
    steady = metrics.source_key("openaev", INTEGRATION_B, "finding")
    _seed_hours(redis, steady, last, 5_000, 4_000)
    assert await metrics.check_baseline(now=at) == []
    small = metrics.source_key("opencti", INTEGRATION_A, "create")
    metrics._last_checked_hour = None
    _seed_hours(redis, small, last, metrics.BASELINE_FLOOR - 1, 1)
    assert await metrics.check_baseline(now=at) == []


async def test_the_pass_outcomes_answer_the_inbox_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.builtin_tools import ctem_admin
    from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
    from app.services.ctem.signals import signal_inbox as ctem_signal_inbox
    from app.services.ctem.sources import evidence_health as ctem_evidence_health
    from app.services.ctem.surface import attack_surface as ctem_attack_surface

    async def none(*_a: Any, **_k: Any) -> Any:
        return None

    async def empty(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def depth() -> int:
        return 1_161_341

    async def read_all() -> dict[str, Any]:
        return {}

    async def summary(value: int | None) -> dict[str, Any]:
        return {"depth": value, "drain_eta_minutes": None, "deferral_reason": "pass_budget_reached"}

    monkeypatch.setattr(ctem_attack_surface, "list_passes", empty)
    monkeypatch.setattr(ctem_attack_surface, "why_no_pass", none)
    monkeypatch.setattr(ctem_inventory_staleness, "last_outcome", none)
    monkeypatch.setattr(ctem_evidence_health, "last_outcome", none)
    monkeypatch.setattr(ctem_pass_runs, "read_all", read_all)
    monkeypatch.setattr(ctem_signal_inbox, "depth", depth)
    monkeypatch.setattr(metrics, "summary", summary)
    outcomes = await ctem_admin.pass_outcomes(None, uuid.uuid4())
    assert outcomes["signal_inbox_depth"] == 1_161_341
    assert outcomes["signal_inbox"]["deferral_reason"] == "pass_budget_reached"


async def test_the_summary_of_an_empty_inbox_reads_nothing_more() -> None:
    assert await metrics.summary(0) == {"depth": 0}
    assert await metrics.summary(None) == {"depth": None}


async def test_the_inbox_tool_is_admin_only_and_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.services import organizations
    from app.services.builtin_tools import ctem_admin

    defs, executor = ctem_admin.build_ctem_admin_tools(user_id=str(uuid.uuid4()))
    (tool,) = [d for d in defs if d.name == ctem_admin.PASS_OUTCOMES_TOOL]
    assert tool.read_only and not tool.always_ask and "inbox" in tool.input_schema["properties"]
    registered = executor.handler(ctem_admin.PASS_OUTCOMES_TOOL)
    assert registered is not None

    async def handler(**kwargs: Any) -> str:
        return str(await registered(**kwargs))

    class _Session:
        def __init__(self, user: Any) -> None:
            self.user = user

        async def get(self, *_a: Any) -> Any:
            return self.user

        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(database, "async_session", lambda: _Session(SimpleNamespace(is_admin=False)))
    assert (await handler(inbox="provider")).startswith("Refused: this CTEM tool is for an admin")

    dims = ["provider", "event_key"]
    monkeypatch.setattr(database, "async_session", lambda: _Session(SimpleNamespace(is_admin=True)))

    class _Intake(_Db):
        async def __aenter__(self) -> _Intake:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(database, "intake_session", lambda: _Intake(dims))

    async def _read(_name: str) -> None:
        return None

    async def _history(*_a: Any, **_k: Any) -> tuple[list[Any], bool]:
        return [], False

    async def _rate(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(pass_records, "read", _read)
    monkeypatch.setattr(pass_records, "history", _history)
    monkeypatch.setattr(metrics, "accepted_per_minute", _rate)
    answer = json.loads(await handler(inbox="true"))
    assert answer["total"] == len(SEED) and answer["group_by"] == dims
    assert answer["deferral_reason"] == "no_run_kept" and len(answer["head"]) == len(SEED)
    assert json.loads(await handler(inbox="provider, event_key"))["group_by"] == dims
    assert (await handler(inbox="payload")).startswith("Refused: group_by")


class _OldestSession:
    """An intake session answering one ``min(created_at)``."""

    def __init__(self, oldest: datetime | None) -> None:
        self.oldest = oldest
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return SimpleNamespace(scalar_one_or_none=lambda: self.oldest)

    async def __aenter__(self) -> _OldestSession:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


def _gauge() -> float:
    return float(metrics.OLDEST_AGE_GAUGE._value.get())


async def test_every_pass_sets_the_oldest_age_gauge_and_zero_once_drained(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    backlog = _OldestSession(NOW - timedelta(days=9))
    monkeypatch.setattr(database, "intake_session", lambda: backlog)
    assert await metrics.refresh_oldest_age(now=NOW) == 9 * 24 * 3600.0
    assert _gauge() == 9 * 24 * 3600.0
    assert "min(ctem_signal_inbox.created_at)" in _sql(backlog.statements[0])

    monkeypatch.setattr(database, "intake_session", lambda: _OldestSession(None))
    assert await metrics.refresh_oldest_age(now=NOW) == 0.0
    assert _gauge() == 0.0


async def test_an_unreadable_inbox_leaves_the_oldest_age_gauge_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    metrics.OLDEST_AGE_GAUGE.set(42.0)

    def _down() -> Any:
        raise RuntimeError("database down")

    monkeypatch.setattr(database, "intake_session", _down)
    assert await metrics.refresh_oldest_age(now=NOW) is None
    assert _gauge() == 42.0


async def test_the_summary_of_an_empty_inbox_zeroes_the_oldest_age_gauge() -> None:
    metrics.OLDEST_AGE_GAUGE.set(777_600.0)
    await metrics.summary(0)
    assert _gauge() == 0.0


async def test_the_inbox_pass_refreshes_the_oldest_age_gauge(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import inbox_drain
    from app.services.ctem.scheduling import background_passes as ctem_background_passes

    calls: list[str] = []

    async def _track(_name: str, _settings: Any, work: Any) -> dict[str, int]:
        await work
        return {"recorded": 0}

    async def _drain(**_k: Any) -> dict[str, int]:
        return {"recorded": 0}

    async def _refresh(**_k: Any) -> float:
        calls.append("refresh")
        return 0.0

    async def _baseline(**_k: Any) -> list[dict[str, Any]]:
        calls.append("baseline")
        return []

    monkeypatch.setattr(ctem_pass_runs, "track", _track)
    monkeypatch.setattr(inbox_drain, "drain_within", _drain)
    monkeypatch.setattr(metrics, "refresh_oldest_age", _refresh)
    monkeypatch.setattr(metrics, "check_baseline", _baseline)
    await ctem_background_passes._signal_inbox(deadline=0.0)
    assert calls == ["refresh", "baseline"]


def test_recorded_hour_and_day_are_count_dimensions_on_the_creation_time() -> None:
    assert {"recorded_hour", "recorded_day"} <= set(ctem_signals.COUNT_DIMENSIONS)
    for unit in ("hour", "day"):
        column = ctem_signals._recorded_column(unit)
        literal = _sql(column, literal=True)
        assert f"'{unit}'" in literal and "'UTC'" in literal and "created_at" in literal


def test_age_buckets_cover_every_age() -> None:
    assert metrics.age_bucket(0) == "lt_15m"
    assert metrics.age_bucket(899) == "lt_15m"
    assert metrics.age_bucket(3600) == "lt_6h"
    assert metrics.age_bucket(30 * 24 * 3600) == "ge_7d"
