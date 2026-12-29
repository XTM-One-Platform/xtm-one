# SPDX-License-Identifier: Apache-2.0

"""Signal intake keeps ahead of production volume (#5235).

On ctem.one (build e623fcb) the inbox backlog sat at 1,053 to 1,465 deliveries, about 70 saves an hour
"took over 5s, left for retry" and the worker event loop was blocked about 12 times an hour. The loop-blocked
stacks named CPU work of other passes on the worker loop (the primary asset index build, the identifier
normalisation of the asset lookup), so a recording waiting on that loop ran past its 5 s budget. And:

- retried deliveries waited behind every 0-attempt row of the backlog (the backlog reads fewest attempts first);
- one DB connect timeout in a drain worker failed the pass's whole TaskGroup;
- ``drain_eta_minutes`` followed the 60-minute rates and lagged a burst by up to an hour.

No DB: the inbox session and the recorder are doubles, the statements are compiled and read.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.assets import primary_assets
from app.services.ctem.cases import inbox_drain
from app.services.ctem.reporting import signal_inbox_metrics as metrics
from app.services.ctem.scoping import gate_reads
from app.services.ctem.signals import signal_inbox as inbox

# The inbox imports it on its first fold (0.2 s): loaded here, the load test measures the drain alone.
from app.services.ctem.signals import signal_listeners as _listeners  # noqa: F401
from app.services.inventory import asset_store as store


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


class _ClaimSession:
    """Answers each SELECT with the next list of rows; records every statement."""

    def __init__(self, answers: list[list[Any]]) -> None:
        self.answers = list(answers)
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        rows = self.answers.pop(0) if type(statement).__name__.lower() == "select" and self.answers else []
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows), rowcount=len(rows))


def _selects(db: _ClaimSession) -> list[Any]:
    return [s for s in db.statements if type(s).__name__.lower() == "select"]


# -- 4. Fair claim order -----------------------------------------------------------------------------


async def test_the_retry_lane_claims_retried_rows_oldest_first_ahead_of_the_backlog() -> None:
    retried = SimpleNamespace(id="retried", attempts=2, created_at=1)
    fresh_backlog = [SimpleNamespace(id=f"b{i}", attempts=0, created_at=100 + i) for i in range(5)]
    db = _ClaimSession([[], [], [retried], fresh_backlog])
    rows = await inbox.claim(db, 200)
    assert rows[0].id == "retried"
    lane = _sql(_selects(db)[2])
    assert "ctem_signal_inbox.attempts > " in lane
    assert "ORDER BY ctem_signal_inbox.created_at" in lane
    assert "ORDER BY ctem_signal_inbox.attempts" not in lane
    assert "FOR UPDATE SKIP LOCKED" in lane
    assert "dead_lettered_at IS NULL" in lane and "claimed_until IS NULL OR" in lane
    assert _selects(db)[2]._limit_clause.value == int(200 * inbox.RETRY_SHARE)
    # The backlog takes what the lanes left: the batch is never short.
    assert _selects(db)[3]._limit_clause.value == 200 - 1


async def test_the_retry_lane_never_heads_a_whole_batch() -> None:
    """A delivery that keeps timing out takes at most its share: fresh rows still fill the batch."""
    db = _ClaimSession([[], [], [], []])
    await inbox.claim(db, 50)
    assert _selects(db)[2]._limit_clause.value == max(1, int(50 * inbox.RETRY_SHARE)) < 50


async def test_the_retry_lane_keeps_one_row_of_a_small_batch() -> None:
    db = _ClaimSession([[], [], [SimpleNamespace(id="r", attempts=1, created_at=1)], []])
    rows = await inbox.claim(db, 3)
    assert _selects(db)[2]._limit_clause.value == 1
    assert [row.id for row in rows] == ["r"]


async def test_a_retried_row_is_held_out_of_the_next_claims_for_its_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed row is not reclaimable by the next batch of the same pass: ``_retry`` sets its lease ahead."""
    from datetime import UTC, datetime, timedelta

    from app.core import database

    statements: list[Any] = []

    class _Ctx:
        async def __aenter__(self) -> _Ctx:
            return self

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

        async def execute(self, statement: Any) -> None:
            statements.append(statement)

        async def commit(self) -> None:
            return None

    monkeypatch.setattr(database, "async_session", lambda: _Ctx())
    before = datetime.now(UTC)
    await inbox._retry(uuid.uuid4(), "connect timeout")
    params: dict[str, Any] = _params(statements[0])
    assert inbox.RETRY_BACKOFF_SECONDS > 0
    held_until = params["claimed_until"]
    assert held_until >= before + timedelta(seconds=inbox.RETRY_BACKOFF_SECONDS)
    # The claim's live predicate (claimed_until < now) keeps it out until then.
    assert "claimed_until IS NULL OR ctem_signal_inbox.claimed_until <" in _sql(
        (await _claim_statements(inbox, before))[2]
    )


def _params(statement: Any) -> dict[str, Any]:
    """The SET values of an UPDATE, by column name (read off the statement, no dialect)."""
    values: dict[Any, Any] = statement._values
    return {getattr(column, "key", str(column)): getattr(value, "value", value) for column, value in values.items()}


async def _claim_statements(module: Any, now: Any) -> list[Any]:
    db = _ClaimSession([[], [], [], []])
    await module.claim(db, 20, now=now)
    return _selects(db)


def test_the_pass_settings_name_the_retry_share() -> None:
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    assert ctem_pass_runs.signal_inbox_settings()["retry_share"] == inbox.RETRY_SHARE


# -- 5. Failure isolation ----------------------------------------------------------------------------


def _rows(count: int) -> list[Any]:
    return [
        SimpleNamespace(
            id=i,
            provider="openaev",
            integration_id="i",
            event_key="update",
            payload={},
            verified=True,
            attempts=0,
            created_at=i,
        )
        for i in range(count)
    ]


class _Table:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.deleted: list[Any] = []
        self.released: list[Any] = []
        self.claims = 0
        self.fail_claims = 0

    def session(self) -> Any:
        table = self

        class _Session:
            async def __aenter__(self) -> Any:
                if table.fail_claims:
                    table.fail_claims -= 1
                    raise TimeoutError("connect timeout")
                return self

            async def __aexit__(self, *_exc: Any) -> bool:
                return False

            async def execute(self, statement: Any) -> Any:
                table.claims += 1
                waiting = [r for r in table.rows if r.id not in table.deleted and r.id not in table.released]
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: waiting))

            async def commit(self) -> None:
                return None

        return _Session()

    async def delete_many(self, row_ids: list[Any]) -> None:
        self.deleted.extend(row_ids)

    async def give_back(self, row_ids: list[Any]) -> None:
        self.released.extend(row_ids)


def _patch(monkeypatch: pytest.MonkeyPatch, table: _Table, record: Any) -> None:
    from app.core import database

    monkeypatch.setattr(database, "async_session", table.session)
    monkeypatch.setattr(inbox_drain, "record", record)
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    monkeypatch.setattr(inbox, "_delete_many", table.delete_many)
    monkeypatch.setattr(inbox, "_give_back", table.give_back)

    async def retry(_row_id: Any, _error: str) -> None:
        return None

    monkeypatch.setattr(inbox, "_retry", retry)


async def test_one_row_whose_settling_raises_fails_that_row_only(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _Table(_rows(5))
    real = inbox_drain._record_row

    async def record_row(row: Any, counts: dict[str, int]) -> bool:
        if row[0] == 2:
            raise ConnectionError("connect timeout on the retry write")
        return await real(row, counts)

    async def record(*_a: Any, **_k: Any) -> bool:
        return True

    _patch(monkeypatch, table, record)
    monkeypatch.setattr(inbox_drain, "_record_row", record_row)
    counts = await inbox_drain.drain(5)
    assert counts["recorded"] == 4
    assert sorted(table.deleted) == [0, 1, 3, 4]
    # The failed row is never deleted: its lease is given back, its attempts untouched.
    assert table.released == [2]


async def test_a_connect_timeout_in_one_worker_never_fails_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        raise TimeoutError("connect timeout")

    monkeypatch.setattr(inbox_drain, "drain", drain)
    totals: dict[str, int] = {}
    # A worker that meets the error returns instead of raising into the pass's TaskGroup.
    async with asyncio.TaskGroup() as group:
        group.create_task(inbox_drain._drain_worker(10, time.monotonic() + 5, totals))
        sibling = group.create_task(asyncio.sleep(0.01, result="kept"))
    assert sibling.result() == "kept"
    assert totals == {}


# -- 6. Drain estimate -------------------------------------------------------------------------------


def test_the_drain_estimate_follows_the_shortest_window_with_a_rate() -> None:
    after_burst = {
        "settled_per_minute_15m": 40.0,
        "accepted_per_minute_15m": 10.0,
        "settled_per_minute_60m": 12.0,
        "accepted_per_minute_60m": 25.0,
    }
    assert metrics.current_rates(after_burst) == (40.0, 10.0)
    # The hour average says "never drains"; the current pace drains 1,200 in 40 minutes.
    assert metrics.drain_eta_minutes(1_200, 12.0, 25.0) is None
    assert metrics.drain_eta_minutes(1_200, *metrics.current_rates(after_burst)) == 40.0


def test_the_drain_estimate_falls_back_to_the_hour_without_a_recent_pass() -> None:
    quiet = {"settled_per_minute_15m": None, "settled_per_minute_60m": 5.0, "accepted_per_minute_60m": 1.0}
    assert metrics.current_rates(quiet) == (5.0, 1.0)
    assert metrics.current_rates({}) == (None, None)


# -- 2. No CPU build on the worker loop ------------------------------------------------------------------


def test_the_primary_asset_index_build_is_pure_and_runs_in_the_cpu_lane() -> None:
    import inspect

    source = inspect.getsource(primary_assets.load_index)
    compact = "".join(source.split())
    assert "run_in_cpu_lane(partial(_reachers_of_records" in compact
    assert "run_in_cpu_lane(partial(_add_installed" in compact
    assert "run_in_cpu_lane(partial(_shared_index" in compact  # #6299: the digest of the whole index
    assert source.count('lane="bulk"') == 3
    record_id, asset_id = uuid.uuid4(), uuid.uuid4()
    link = primary_assets.Link("billing", "manual", (), "")
    by_asset, asset_ids = primary_assets._reachers_of_records(
        [(record_id, asset_id, "web-02", "x", {"hostname": "web-02"}, "server")], {record_id: [(link, "asset", "")]}
    )
    assert asset_ids == [asset_id]
    primary_assets._add_installed(by_asset, [(asset_id, "nginx", "nginx", "1.25.3")])
    assert by_asset[asset_id].links and by_asset[asset_id].versions == {"nginx": {"1.25.3"}}


def test_the_identifier_scan_of_an_asset_lookup_runs_in_the_cpu_lane() -> None:
    import inspect

    lookup = inspect.getsource(store.match_assets_by_identifier)
    assert "run_in_cpu_lane(partial(_held_identifiers" in "".join(lookup.split())
    assert 'lane="bulk"' in lookup
    asset_id = uuid.uuid4()
    held, by_reference = store._held_identifiers(
        [(asset_id, "crowdstrike", "aid-1", {"ip": ["10.0.0.5"], "hostname": "web-02"})], {("crowdstrike", "aid-1")}
    )
    assert by_reference == {("crowdstrike", "aid-1"): {asset_id}}
    assert any(asset_id in ids for ids in held.values())


async def test_bulk_builds_never_hold_a_place_of_the_gate_lane() -> None:
    """Review of #5240: seconds-long builds queue on their own lane; a gate step never waits behind them."""
    import threading

    from app.services.ctem.core import cpu_lanes

    release = threading.Event()
    running: list[str] = []

    def build() -> str:
        running.append("bulk")
        release.wait(5)
        return "built"

    builds = [asyncio.ensure_future(cpu_lanes.run_in_cpu_lane(build, lane="bulk")) for _ in range(3)]
    for _ in range(50):
        if running:
            break
        await asyncio.sleep(0.01)
    started = time.monotonic()
    decisions = await asyncio.gather(*(cpu_lanes.run_in_cpu_lane(lambda: "decided") for _ in range(4)))
    waited = time.monotonic() - started
    assert decisions == ["decided"] * 4
    assert waited < 1.0
    assert running == ["bulk"]
    assert cpu_lanes.BULK_LANE_SIZE == 1
    release.set()
    assert await asyncio.gather(*builds) == ["built"] * 3


# -- 3. and 7. Load: 1,500 signals within a stated budget, the loop never blocked ---------------------------


#: The stated budget of the load test: 1,500 deliveries on 4 workers with a 2 ms recording (production
#: measured 0.1 s a delivery, scaled 1:50). A drain within it keeps 70 saves an hour of retries at zero.
LOAD_DELIVERIES = 1_500
LOAD_BUDGET_SECONDS = 10.0
#: The loop watchdog's stall threshold is 2 s; the test asks a hundred times less of the drain itself.
LOOP_LAG_LIMIT_SECONDS = 0.2


async def test_a_backlog_of_1500_drains_within_budget_without_blocking_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _rows(LOAD_DELIVERIES)
    deleted: set[Any] = set()
    leased: set[Any] = set()

    class _Session:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

        async def commit(self) -> None:
            return None

    async def claim(_db: Any, limit: int, **_k: Any) -> list[Any]:
        batch = [r for r in rows if r.id not in deleted and r.id not in leased][:limit]
        leased.update(r.id for r in batch)
        return batch

    async def record(*_a: Any, **_k: Any) -> bool:
        await asyncio.sleep(0.002)
        return True

    async def delete_many(row_ids: list[Any]) -> None:
        deleted.update(row_ids)
        leased.difference_update(row_ids)

    async def give_back(row_ids: list[Any]) -> None:
        leased.difference_update(row_ids)

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return set()

    async def absorb(batch: list[Any], **_k: Any) -> tuple[list[Any], int]:
        return batch, 0

    async def ready(_deadline: float) -> bool:
        return True

    from app.core import database

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(inbox, "claim", claim)
    monkeypatch.setattr(inbox_drain, "record", record)
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    monkeypatch.setattr(inbox, "_delete_many", delete_many)
    monkeypatch.setattr(inbox, "_give_back", give_back)
    monkeypatch.setattr(inbox, "_superseded", nothing)
    monkeypatch.setattr(inbox, "_fold_into_later", nothing)
    monkeypatch.setattr(inbox, "absorb_waiting", absorb)
    monkeypatch.setattr(gate_reads, "cached_reads_ready", ready)
    monkeypatch.setattr(inbox, "DRAIN_WORKERS", 4)

    lags: list[float] = []
    done = asyncio.Event()

    async def heartbeat() -> None:
        interval = 0.01
        while not done.is_set():
            at = time.monotonic()
            await asyncio.sleep(interval)
            lags.append(time.monotonic() - at - interval)

    beat = asyncio.create_task(heartbeat())
    started = time.monotonic()
    totals = await inbox_drain.drain_within(deadline=started + LOAD_BUDGET_SECONDS + 5)
    took = time.monotonic() - started
    done.set()
    await beat
    assert len(deleted) == LOAD_DELIVERIES, totals
    assert totals.get("retried", 0) == 0
    assert took < LOAD_BUDGET_SECONDS
    assert max(lags, default=0.0) < LOOP_LAG_LIMIT_SECONDS
