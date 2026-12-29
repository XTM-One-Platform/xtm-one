# SPDX-License-Identifier: Apache-2.0

"""#6359: the decision batch's related-signals read is bounded, timed apart, and never eats the decision window.

On ctem.one (20 Dec 2026) every ``lookup_retry`` run ended partial with ``rows_decided 0``: one ranked query over
every signal of the batch's subjects, run lazily inside the first row's decision, held the pass's connection
17-21 s. The per-row cut cannot end a statement already running, so no row was decided and nothing committed.

Now the read runs before the rows (phase ``related_read``), one ``LIMIT`` descent per subject, chunked, each
chunk under a server statement timeout ending at a share of the decision window. A subject not read in time
defers its rows (no attempt charged); the others are decided and committed. Fake clock, fake session.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.scoping import case_join, opening_pause
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 20, 10, 30, tzinfo=UTC)
ORG = uuid.uuid4()


class _Nested:
    def __init__(self, db: _Db) -> None:
        self.db = db

    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _CancelledError(Exception):
    """asyncpg's QueryCanceledError, as the statement timeout raises it (SQLSTATE 57014)."""

    sqlstate = "57014"


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def first(self) -> Any:
        return ("30s", "x")

    def scalars(self) -> _Result:
        return self


class _Db:
    """A session whose related read takes *read_seconds* on the fake clock, cancelled past the server timeout."""

    def __init__(self, clock: SimpleNamespace, stored: list[Any], read_seconds: float) -> None:
        self.info: dict[str, Any] = {}
        self.clock = clock
        self.stored = stored
        self.read_seconds = read_seconds
        self.timeout: float | None = None
        self.reads = 0
        self.timeouts: list[str] = []

    def begin_nested(self) -> _Nested:
        return _Nested(self)

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        sql = str(statement.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
        if "statement_timeout" in sql:
            self.timeouts.append(str((params or {}).get("ms")))
            if "current_setting" in sql:
                self.timeout = int((params or {})["ms"]) / 1000
            return _Result([])
        self.reads += 1
        if self.timeout is not None and self.read_seconds > self.timeout:
            # The server cancels the statement at its timeout: the connection is held that long, never longer.
            self.clock.t += self.timeout
            raise _CancelledError("canceling statement due to statement timeout")
        self.clock.t += self.read_seconds
        return _Result(
            [
                SimpleNamespace(
                    id=row.id,
                    organization_id=row.organization_id,
                    subject_kind=row.subject_kind,
                    subject=row.subject_ref.lower(),
                    recorded_by=row.recorded_by,
                    lens=row.lens,
                    source_provider=row.source_provider,
                    verdict="",
                    trigger_path=row.trigger_path,
                    subject_label=row.subject_label,
                    source_external_id=row.source_external_id,
                    evidence=None,
                )
                for row in self.stored
            ]
        )

    async def get(self, _model: Any, _key: Any) -> Any:
        return SimpleNamespace(is_admin=True)


def _row(n: int, subjects: int = 5) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=ORG,
        state="to_validate",
        trigger_path="asset_finding",
        lens="internal",
        subject_kind="host",
        subject_ref=f"Host-{n % subjects}",
        source_provider="edr",
        source_external_id=None,
        subject_label=f"host-{n}",
        evidence={},
        dedupe_key=f"edr:{n}",
        recorded_by="system",
        recorded_by_agent_id=None,
        decision={},
        updated_at=None,
        gate_attempted_at=None,
        case_id=None,
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    now = SimpleNamespace(t=1000.0, decided=[])
    monkeypatch.setattr(time, "monotonic", lambda: now.t)

    async def _profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(software=[])

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, _reader: Any, _deadline: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _paused(_db: Any) -> set[str]:
        return set()

    def _decide(_profile: Any, _facts: Any, *, related: Any, **_kw: Any) -> Any:
        now.t += 0.05
        now.decided.append(len(related))
        return SimpleNamespace(
            state="watchlist", record={"outcome": "watchlist", "state": "watchlist", "reason_code": "score_missing"}
        )

    monkeypatch.setattr(store, "_profile", _profile)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "_bulk_scenarios", _scenarios)
    monkeypatch.setattr(store, "_drop_inventory_held", _none)
    monkeypatch.setattr(store, "facts_of", lambda _row: None)
    monkeypatch.setattr(gate, "decide", _decide)
    monkeypatch.setattr(opening_pause, "read_paused_verticals", _paused)
    monkeypatch.setattr(case_join, "covering_case", _none)
    return now


async def test_a_read_that_does_not_answer_defers_its_rows_and_never_eats_the_window(clock: SimpleNamespace) -> None:
    rows = [_row(n) for n in range(25)]
    # The production figure: the ranked read took 17-21 s; the decision window here is 10 s.
    db = _Db(clock, rows, read_seconds=18.0)
    phases: dict[str, float] = {}
    started = clock.t
    counts = await store._decide_again(
        db,  # type: ignore[arg-type]
        rows,
        now=NOW,
        isolate=True,
        prefetched=True,
        deadline=started + 10.0,
        phases=phases,
        row_seconds=4.0,
    )
    # The server cut the read at its bound (half the window, at most RELATED_READ_SECONDS): never 18 s.
    assert phases["related_read"] <= store.RELATED_READ_SECONDS + 0.01
    assert clock.t - started < 10.0
    # Every row whose subject was not read is deferred, none failed, none decided without its related signals.
    assert counts == {"deferred": 25}
    assert not clock.decided


async def test_a_read_in_time_decides_every_row_with_the_same_related_signals(clock: SimpleNamespace) -> None:
    rows = [_row(n) for n in range(25)]
    db = _Db(clock, rows, read_seconds=0.3)
    phases: dict[str, float] = {}
    counts = await store._decide_again(
        db,  # type: ignore[arg-type]
        rows,
        now=NOW,
        isolate=True,
        prefetched=True,
        deadline=clock.t + 10.0,
        phases=phases,
        row_seconds=4.0,
    )
    assert counts == {"watchlist": 25}
    # Timed as its own phase, never inside a row's decision (decide_related stays near zero).
    assert phases["related_read"] == pytest.approx(0.3, abs=0.01)
    assert phases.get("decide_related", 0.0) < 0.01
    # Each row sees the 4 other signals of its subject (25 rows on 5 subjects), as before #6359.
    assert clock.decided == [4] * 25
    assert db.timeouts, "the read carries a server statement timeout"


async def test_the_subjects_are_read_by_chunks_and_a_late_chunk_only_defers_its_own(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "RELATED_READ_CHUNK", 10)
    rows = [_row(n, subjects=30) for n in range(30)]
    # 3 chunks of 10 subjects at 1.5 s each, a 4 s bound: the third chunk has 1 s left and is cancelled.
    db = _Db(clock, rows, read_seconds=1.5)
    counts = await store._decide_again(
        db,  # type: ignore[arg-type]
        rows,
        now=NOW,
        isolate=True,
        prefetched=True,
        deadline=clock.t + 20.0,
        row_seconds=4.0,
    )
    assert db.reads == 3
    assert counts == {"watchlist": 20, "deferred": 10}


async def test_outside_a_deadline_an_unread_subject_reads_its_own_as_before(clock: SimpleNamespace) -> None:
    held = store._DecidePass()
    row = _row(1)
    held.subjects[id(row)] = (ORG, "host", "host-1", "system", False)
    held.related = {}
    held.unread.add(id(row))
    token = store._DECIDE_PASS.set(held)
    try:
        assert await store._pass_related(_Db(clock, [], 0.0), held, row) is None  # type: ignore[arg-type]
        held.defer_unread = True
        with pytest.raises(store.RelatedReadUnfinishedError):
            await store._pass_related(_Db(clock, [], 0.0), held, row)  # type: ignore[arg-type]
    finally:
        store._DECIDE_PASS.reset(token)


def test_the_read_bound_is_a_share_of_the_window_never_past_its_ceiling() -> None:
    assert store.related_read_until(110.0, now=100.0) == pytest.approx(100.0 + store.RELATED_READ_SECONDS)
    assert store.related_read_until(103.0, now=100.0) == pytest.approx(100.0 + 3.0 * store.RELATED_READ_SHARE)
    assert store.related_read_until(99.0, now=100.0) == pytest.approx(100.0)
