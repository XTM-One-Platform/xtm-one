# SPDX-License-Identifier: Apache-2.0

"""#6607: the version recheck of an inventory sync has its share of the wall budget and stays owed until it ends.

It ran last under one deadline the held recheck spent, left no flag when it was cut, and the pass read
``completed``. Pure checks: the database and the gate are stubbed, the signals are rows of a list.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services import organizations
from app.services.ctem.core import pass_records
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import import_jobs
from app.services.inventory import sync as osync

CHROME = "Google Chrome"
ZOOM = "Zoom Workplace"
OLD = datetime(2026, 12, 1, tzinfo=UTC)


class _Clock:
    """The sync's clock: only the work moves it, so a budget never depends on the machine's speed."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _Db:
    is_active = True

    def __init__(self) -> None:
        self.commits = 0

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    def begin_nested(self) -> _Nested:
        return _Nested()


class _Signals:
    """Parked signals, oldest first, read by the real matcher the way the store's scan reads them."""

    def __init__(self, products: list[str]) -> None:
        self.rows = [
            SimpleNamespace(id=uuid.UUID(int=i + 1), at=OLD + timedelta(seconds=i), product=product, decided=0)
            for i, product in enumerate(products)
        ]
        self.reads: list[int] = []
        self.bounds: list[tuple[datetime, datetime | None]] = []
        self.slow = 0.0
        self.clock = _Clock()
        self.fail: BaseException | None = None
        #: Candidates one round reads at most (the match budget and scan cap).
        self.scan = 1000

    async def recheck(
        self, _db: Any, *, since: datetime, until: datetime | None, batch: int, matcher: Any, **_kw: Any
    ) -> dict[str, int]:
        self.clock.now += self.slow
        if self.fail is not None:
            raise self.fail
        self.bounds.append((since, until))
        after = matcher.after or (datetime.min.replace(tzinfo=UTC), uuid.UUID(int=0))
        waiting = sorted((r for r in self.rows if r.at < since and (r.at, r.id) > after), key=lambda r: (r.at, r.id))
        page = waiting[: self.scan]
        self.reads.extend(r.id.int for r in page)
        ids, last, read_all = matcher.pick([(r.id, r.at, [r.product], [], "version_not_verified") for r in page], batch)
        matcher.after = last or matcher.after
        matcher.exhausted = read_all and len(page) == len(waiting)
        matcher.unfinished = not matcher.exhausted and len(ids) < batch
        for row in self.rows:
            if row.id in ids:
                row.decided += 1
                row.at = datetime.now(UTC)
        return {"to_validate": len(ids)} if ids else {}

    def decided(self) -> list[int]:
        return [r.decided for r in self.rows]


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(signals=_Signals([]), stored=([], []), stored_calls=0, held=0, source=0, tracked=[])
    state.held_slow = state.source_slow = 0.0
    state.held_rows = state.source_rows = 0
    state.held_error = None
    state.clock = _Clock()
    monkeypatch.setattr(osync, "time", state.clock)

    async def primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def recheck(db: Any, **kw: Any) -> dict[str, int]:
        state.signals.clock = state.clock
        return cast(dict[str, int], await state.signals.recheck(db, **kw))

    async def stored(_db: Any, **_kw: Any) -> tuple[list[str], list[str]]:
        state.stored_calls += 1
        return cast(tuple[list[str], list[str]], state.stored)

    async def take(part: str, batch: int) -> dict[str, int]:
        state.clock.now += getattr(state, f"{part}_slow")
        taken = min(batch, getattr(state, f"{part}_rows"))
        setattr(state, f"{part}_rows", getattr(state, f"{part}_rows") - taken)
        setattr(state, part, getattr(state, part) + 1)
        return {"watchlist": taken}

    async def held(_db: Any, *, batch: int, **_kw: Any) -> dict[str, int]:
        if state.held_error is not None:
            raise state.held_error
        return await take("held", batch)

    async def source(_db: Any, *, batch: int, **_kw: Any) -> dict[str, int]:
        return await take("source", batch)

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    async def left(part: str) -> int:
        return int(getattr(state, f"{part}_rows"))

    async def track(_name: str, settings: dict[str, Any], work: Any) -> Any:
        outcome = await work
        state.tracked.append((ctem_pass_runs.state_of(outcome), settings))
        return outcome

    monkeypatch.setattr(organizations, "get_primary", primary)
    monkeypatch.setattr(store, "recheck_version_unverified", recheck)
    monkeypatch.setattr(store, "stored_products", stored)
    monkeypatch.setattr(store, "prefetch_held", nothing)
    monkeypatch.setattr(store, "recheck_held", held)
    monkeypatch.setattr(store, "recheck_source_unmatched", source)
    monkeypatch.setattr(store, "count_held", lambda *_a, **_k: left("held"))
    monkeypatch.setattr(store, "count_source_unmatched", lambda *_a, **_k: left("source"))
    monkeypatch.setattr(ctem_pass_runs, "track", track)
    return state


async def _run(
    previous: dict[str, Any], *, read: list[str] | None = None, held: bool = False, source: bool = False
) -> dict[str, Any]:
    """One signal side as :func:`run_sync` starts it; the result as the sync row keeps it (JSON)."""
    result: dict[str, Any] = {}
    await osync._signal_recheck(
        cast(Any, _Db()),
        cast(Any, SimpleNamespace(section="assets", source="intune")),
        SimpleNamespace(error=None, left_out=None),
        result,
        previous,
        held=held,
        source=source,
        versions=read,
        written=read,
        sweep=osync.VersionSweep.due(previous, read=bool(read)),
    )
    return cast(dict[str, Any], json.loads(json.dumps(result)))


@pytest.mark.asyncio
async def test_a_large_held_backlog_leaves_the_other_parts_their_share(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    monkeypatch.setattr(osync, "RECHECK_WALL_SECONDS", 240.0)
    stubs.held_rows, stubs.held_slow = 100_000, 14.0
    stubs.source_rows = 5
    stubs.signals = _Signals([CHROME] * 3)
    result = await _run({}, read=[CHROME], held=True, source=True)
    assert stubs.source >= 1 and stubs.source_rows == 0
    assert stubs.signals.decided() == [1, 1, 1]
    assert stubs.held > 10 and result["held_recheck_pending"] is True
    assert "version_recheck_pending" not in result and "source_recheck_pending" not in result
    assert stubs.tracked[0][0] == pass_records.PARTIAL


@pytest.mark.asyncio
async def test_a_large_version_backlog_leaves_the_held_part_its_share(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    monkeypatch.setattr(osync, "RECHECK_WALL_SECONDS", 240.0)
    monkeypatch.setattr(osync, "RECHECK_SYNC_BATCH", 1)
    stubs.signals = _Signals([CHROME] * 500)
    stubs.signals.slow = 5.0
    stubs.held_rows = 3
    result = await _run({}, read=[CHROME], held=True)
    assert stubs.held_rows == 0 and "held_recheck_pending" not in result
    assert result["version_recheck_pending"]["after"]


@pytest.mark.asyncio
async def test_the_time_a_part_leaves_goes_to_the_one_its_share_cut(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    """Versions run before held and need more than half the budget; held needs almost none of its own."""
    monkeypatch.setattr(osync, "RECHECK_WALL_SECONDS", 240.0)
    monkeypatch.setattr(osync, "RECHECK_SYNC_BATCH", 1)
    stubs.signals = _Signals([CHROME] * 12)
    stubs.signals.slow = 15.0
    stubs.held_rows = 1
    result = await _run({}, read=[CHROME], held=True)
    assert stubs.signals.decided() == [1] * 12
    assert "version_recheck_pending" not in result
    assert result["signal_recheck"]["versions"] == {"to_validate": 12}
    assert stubs.tracked[0][0] == pass_records.COMPLETED


@pytest.mark.asyncio
async def test_the_wall_budget_still_bounds_the_whole_signal_side(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    monkeypatch.setattr(osync, "RECHECK_WALL_SECONDS", 240.0)
    monkeypatch.setattr(osync, "RECHECK_SYNC_BATCH", 1)
    monkeypatch.setattr(osync, "RECHECK_MAX_ROUNDS", 100_000)
    stubs.signals = _Signals([CHROME] * 500)
    stubs.signals.slow = stubs.held_slow = stubs.source_slow = 10.0
    stubs.held_rows = stubs.source_rows = 100_000
    started = stubs.clock.now
    result = await _run({}, read=[CHROME], held=True, source=True)
    assert 240.0 <= stubs.clock.now - started <= 250.0  # at most the batch under way
    assert all(result[field] for field in osync.OWED_FIELDS)


@pytest.mark.asyncio
async def test_a_part_that_fails_on_unused_time_is_not_taken_a_third_time(stubs: SimpleNamespace) -> None:
    calls = 0

    async def fails(part: osync._Part) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        part.out_of_time = calls == 1
        return {"error": "x"}

    token = osync._RECHECK_DEADLINE.set(stubs.clock.now + 5)
    try:
        assert await osync._share_budget([("held", fails)]) == {"held": {"error": "x"}}
    finally:
        osync._RECHECK_DEADLINE.reset(token)
    assert calls == 2


@pytest.mark.asyncio
async def test_the_round_cap_with_candidates_left_is_owed_and_drained_with_no_new_read(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    monkeypatch.setattr(osync, "RECHECK_SYNC_BATCH", 1)
    stubs.signals = _Signals([CHROME] * (osync.RECHECK_MAX_ROUNDS + 5))
    first = await _run({}, read=[CHROME])
    assert sum(stubs.signals.decided()) == osync.RECHECK_MAX_ROUNDS
    assert first["signal_recheck"]["versions"]["truncated"] is True and first["signal_recheck"]["stopped"] is True
    assert stubs.tracked[0][0] == pass_records.PARTIAL
    assert first["version_recheck_pending"]["after"]
    # No list of products on the sync row.
    assert CHROME not in json.dumps(first)

    # The next run changed no software: the products come from the stored inventory.
    stubs.stored = ([CHROME], [CHROME])
    second = await _run(first)
    assert stubs.stored_calls == 1 and stubs.tracked[1][1]["versions_owed"] is True
    assert stubs.signals.decided() == [1] * (osync.RECHECK_MAX_ROUNDS + 5)
    assert "version_recheck_pending" not in second
    assert stubs.tracked[1][0] == pass_records.COMPLETED


@pytest.mark.asyncio
async def test_an_end_on_an_unfinished_round_is_owed(monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace) -> None:
    monkeypatch.setattr(osync, "RECHECK_MAX_ROUNDS", 2)
    stubs.signals = _Signals([ZOOM] * 10)
    stubs.signals.scan = 3
    result = await _run({}, read=[CHROME])
    assert result["signal_recheck"]["versions"] == {"truncated": True}
    assert result["version_recheck_pending"]["after"][1] == str(uuid.UUID(int=6))
    assert stubs.tracked[0][0] == pass_records.PARTIAL


@pytest.mark.asyncio
async def test_an_owed_recheck_goes_on_after_the_candidates_that_name_no_product(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    monkeypatch.setattr(osync, "RECHECK_MAX_ROUNDS", 2)
    stubs.signals = _Signals([ZOOM] * 8 + [CHROME])
    stubs.signals.scan = 3
    stubs.stored = ([CHROME], [CHROME])
    first = await _run({}, read=[CHROME])
    assert stubs.signals.reads == [1, 2, 3, 4, 5, 6] and sum(stubs.signals.decided()) == 0
    second = await _run(first)
    assert stubs.signals.reads[6:] == [7, 8, 9]
    assert stubs.signals.decided()[-1] == 1
    assert "version_recheck_pending" not in second


@pytest.mark.asyncio
async def test_a_new_read_joins_the_owed_recheck_and_never_sends_it_back_first(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    """A read on every run: the later candidates are still reached, then the oldest are read for the new products."""
    monkeypatch.setattr(osync, "RECHECK_MAX_ROUNDS", 1)
    stubs.signals = _Signals([ZOOM, ZOOM, "Other", CHROME])
    stubs.signals.scan = 2
    result = await _run({}, read=[CHROME])
    assert stubs.signals.reads == [1, 2]
    # The next read wrote Zoom alone; Chrome, owed by the first one, is in the inventory.
    stubs.stored = ([CHROME, ZOOM], [CHROME, ZOOM])
    result = await _run(result, read=[ZOOM])
    assert stubs.signals.reads[2:] == [3, 4]
    assert stubs.signals.decided() == [0, 0, 0, 1]
    # The end is reached: the oldest candidates are owed to the products read meanwhile, from the oldest.
    assert result["version_recheck_pending"]["after"] is None
    result = await _run(result)
    assert stubs.signals.decided() == [1, 1, 0, 1]


@pytest.mark.asyncio
async def test_a_signal_decided_for_an_owed_recheck_is_not_decided_again_by_the_next_run(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    monkeypatch.setattr(osync, "RECHECK_MAX_ROUNDS", 2)
    monkeypatch.setattr(osync, "RECHECK_SYNC_BATCH", 2)
    stubs.signals = _Signals([CHROME] * 5)
    stubs.stored = ([CHROME], [CHROME])
    first = await _run({}, read=[CHROME])
    await _run(first)
    assert stubs.signals.decided() == [1] * 5
    since, until = stubs.signals.bounds[-1]
    assert since == datetime.fromisoformat(first["version_recheck_pending"]["since"])
    assert until is not None and since < until


@pytest.mark.asyncio
async def test_a_failed_version_recheck_is_owed_at_its_position(
    monkeypatch: pytest.MonkeyPatch, stubs: SimpleNamespace
) -> None:
    monkeypatch.setattr(osync, "RECHECK_MAX_ROUNDS", 1)
    stubs.signals = _Signals([ZOOM] * 4)
    stubs.signals.scan = 2
    stubs.stored = ([CHROME], [CHROME])
    first = await _run({}, read=[CHROME])
    stubs.signals.fail = RuntimeError("boom")
    second = await _run(first)
    assert "boom" in second["signal_recheck"]["error"]
    assert second["version_recheck_pending"] == first["version_recheck_pending"]
    # A part that returned an error never reads completed.
    assert stubs.tracked[1][0] == pass_records.PARTIAL


@pytest.mark.asyncio
async def test_a_first_held_failure_is_owed(stubs: SimpleNamespace) -> None:
    stubs.held_error = RuntimeError("boom")
    result = await _run({}, held=True)
    assert result["held_recheck_pending"] is True
    assert stubs.tracked[0][0] == pass_records.PARTIAL


def test_a_provider_error_or_a_failed_run_keeps_the_version_debt() -> None:
    debt = {"since": OLD.isoformat(), "after": [OLD.isoformat(), str(uuid.UUID(int=3))], "again": False}
    failed: dict[str, Any] = {}
    osync.keep_source_recheck_owed("assets", failed, {"version_recheck_pending": debt})
    assert failed["version_recheck_pending"] == debt
    quiet: dict[str, Any] = {}
    osync.keep_source_recheck_owed("assets", quiet, {})
    assert "version_recheck_pending" not in quiet


@pytest.mark.asyncio
async def test_the_checkpoint_owes_the_version_recheck_from_its_position() -> None:
    row = SimpleNamespace(last_run_at=None, last_result=None)
    db = _Db()
    # A first recheck: a worker stop leaves it owed from the oldest signal.
    await osync._checkpoint(cast(Any, db), cast(Any, row), {}, held=False, source=False, versions=osync.VersionSweep())
    assert db.commits == 1 and row.last_result["recheck_owed"]["versions"] is True
    assert osync.VersionSweep.owed(row.last_result["version_recheck_pending"]) == osync.VersionSweep()
    # One that goes on, joined by the read of this run: a worker stop keeps both.
    debt = {"since": OLD.isoformat(), "after": [OLD.isoformat(), str(uuid.UUID(int=3))], "again": False}
    sweep = osync.VersionSweep.due({"version_recheck_pending": debt}, read=True)
    await osync._checkpoint(cast(Any, db), cast(Any, row), {}, held=False, source=False, versions=sweep)
    assert row.last_result["version_recheck_pending"] == {**debt, "again": True}


@pytest.mark.asyncio
async def test_a_worker_stop_after_the_checkpoint_leaves_the_version_recheck_owed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = datetime.now(UTC) - timedelta(minutes=1)
    debt = {"since": None, "after": None, "again": False}
    row = SimpleNamespace(
        section="assets",
        last_result={
            "inventory_committed_at": datetime.now(UTC).isoformat(),
            "recheck_owed": {"held": False, "source": False, "versions": True},
            "version_recheck_pending": debt,
        },
        next_run_at=None,
    )

    class _RowDb(_Db):
        async def get(self, *_a: Any) -> Any:
            return row

    monkeypatch.setattr(osync, "next_run", lambda *_a: None)
    await osync._record_failure(
        cast(Any, _RowDb()),
        uuid.uuid4(),
        asyncio.CancelledError(),
        interrupted=True,
        prior=0,
        started=started,
        now=datetime.now(UTC),
    )
    assert row.last_result["recheck_interrupted_at"]
    assert row.last_result["version_recheck_pending"] == debt


def test_an_unreadable_position_starts_from_the_oldest() -> None:
    fresh = osync.VersionSweep()
    for value in (True, {}, {"since": "x", "after": None, "again": False}, {"since": None, "after": ["x"], "again": 1}):
        assert osync.VersionSweep.owed(value or {"since": 1}) == fresh
    assert osync.VersionSweep.owed(None) is None
    assert osync.VersionSweep.due({}, read=False) is None
    assert osync.VersionSweep.due({}, read=True) == fresh


@pytest.mark.asyncio
async def test_an_import_job_keeps_the_rechecks_owed() -> None:
    debt = {"since": None, "after": None, "again": False}
    row = SimpleNamespace(last_run_at=None, last_result={"version_recheck_pending": debt, "error": "x", "added": 9})

    class _RowDb(_Db):
        async def get(self, *_a: Any) -> Any:
            return row

    await import_jobs._record_on_sync(cast(Any, _RowDb()), {"sync_id": str(uuid.uuid4())}, {"new": 1})
    assert row.last_result["version_recheck_pending"] == debt
    assert row.last_result["added"] == 1 and row.last_result["error"] is None
    assert "held_recheck_pending" not in row.last_result
