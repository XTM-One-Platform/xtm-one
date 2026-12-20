# SPDX-License-Identifier: Apache-2.0

"""#6221 slice 2: the recheck's decision batch reads the related signals, the recorders and the case-opening switch
once for the batch, never once a row.

On ctem.one (19 Dec 2026) ``decide_related`` cost 0.15-0.25 s a row: each row ran its own related query, its
recorder's ``User`` read and a ``PlatformSettings`` read for its held-row join. The reads are stubbed at that cost on
a fake clock (the tests count work, never the wall clock).
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services import ctem_case_loop, ctem_case_opening
from app.services import ctem_scope_gate as gate
from app.services import ctem_scope_gate_store as store

NOW = datetime(2026, 12, 19, 6, 0, tzinfo=UTC)
RELATED_QUERY_SECONDS = 0.2
USER_READ_SECONDS = 0.05
SETTINGS_READ_SECONDS = 0.05
ORG = uuid.uuid4()
ALICE = str(uuid.uuid4())
BOB = str(uuid.uuid4())


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Result:
    def __init__(self, rows: list[Any], stored: list[Any]) -> None:
        self._rows = rows
        self._stored = stored

    def all(self) -> list[Any]:
        return self._rows

    def first(self) -> Any:
        # #6359: the read's ``current_setting`` / ``set_config`` of the statement timeout.
        return ("30s", "x")

    def scalars(self) -> _Result:
        # The per-row read of :func:`related_signals` selects the stored rows themselves.
        return _Result(self._stored, self._stored)


class _Db:
    """A session whose reads cost what they cost on ctem.one, on the fake clock, and are counted."""

    def __init__(self, clock: SimpleNamespace, stored: list[Any]) -> None:
        self.info: dict[str, Any] = {}
        self.clock = clock
        self.stored = stored
        self.queries: list[str] = []
        self.timeouts: list[str] = []
        self.user_reads: list[Any] = []

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, statement: Any, _params: Any = None) -> _Result:
        dialect: Any = postgresql.dialect
        sql = str(statement.compile(dialect=dialect()))
        if "statement_timeout" in sql:
            # #6359: the server-side bound of the batch's read, counted apart.
            self.timeouts.append(sql)
            return _Result([], [])
        self.clock.t += RELATED_QUERY_SECONDS
        self.queries.append(sql)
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
                    verdict=(row.evidence or {}).get("verdict"),
                )
                for row in self.stored
            ],
            self.stored,
        )

    async def get(self, _model: Any, key: Any) -> Any:
        self.clock.t += USER_READ_SECONDS
        self.user_reads.append(key)
        return SimpleNamespace(is_admin=False)


def _row(n: int) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=ORG,
        state="new",
        trigger_path="asset_finding",
        lens="internal",
        subject_kind="host",
        subject_ref=f"Host-{n % 5}",
        source_provider="edr",
        source_external_id=None,
        subject_label=f"host-{n % 5}",
        evidence={"verdict": "Malicious" if n % 2 else ""},
        dedupe_key=f"edr:{n}",
        recorded_by=ALICE if n % 2 else BOB,
        recorded_by_agent_id=None,
        decision=None,
        updated_at=None,
        case_id=None,
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    now = SimpleNamespace(t=1000.0, settings_reads=0, related_seen=[])
    monkeypatch.setattr(time, "monotonic", lambda: now.t)

    async def _profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(software=[])

    async def _links(_db: Any, _org: Any) -> Any:
        return None

    async def _no_reader(_db: Any) -> None:
        return None

    async def _scenarios(_db: Any, _reader: Any, _deadline: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _held(*_a: Any) -> None:
        return None

    async def _paused(_db: Any) -> set[str]:
        now.t += SETTINGS_READ_SECONDS
        now.settings_reads += 1
        return set()

    async def _no_case(*_a: Any, **_kw: Any) -> None:
        return None

    def _decide(_profile: Any, _facts: Any, *, related: Any, **_kw: Any) -> Any:
        now.related_seen.append(sorted(r.id for r in related))
        # Held on an admission threshold: the row reaches the held-row join and its case-opening switch read.
        return SimpleNamespace(
            state="watchlist", record={"outcome": "watchlist", "state": "watchlist", "reason_code": "score_missing"}
        )

    monkeypatch.setattr(store, "_profile", _profile)
    monkeypatch.setattr(store, "_primary_assets", _links)
    monkeypatch.setattr(store, "default_scenario_reader", _no_reader)
    monkeypatch.setattr(store, "_bulk_scenarios", _scenarios)
    monkeypatch.setattr(store, "_drop_inventory_held", _held)
    monkeypatch.setattr(store, "facts_of", lambda _row: None)
    monkeypatch.setattr(gate, "decide", _decide)
    monkeypatch.setattr(ctem_case_opening, "read_paused_verticals", _paused)
    monkeypatch.setattr(ctem_case_loop, "covering_case", _no_case)
    return now


async def test_a_25_row_batch_reads_related_once_each_recorder_once_and_the_switch_once(
    clock: SimpleNamespace,
) -> None:
    rows = [_row(n) for n in range(25)]
    db = _Db(clock, rows)
    phases: dict[str, float] = {}
    counts = await store._decide_again(db, rows, now=NOW, isolate=True, prefetched=True, phases=phases)  # type: ignore[arg-type]

    assert counts == {"watchlist": 25}
    assert len(db.queries) == 1, "one bulk related query for the batch"
    # #6359: one ``ORDER BY id LIMIT`` descent per subject, never a window ranking every signal of the subjects.
    assert "row_number()" not in db.queries[0]
    assert "UNION ALL" in db.queries[0] and "ORDER BY ctem_signals.id" in db.queries[0] and "LIMIT" in db.queries[0]
    assert db.timeouts, "the read runs under a server statement timeout"
    assert sorted(map(str, db.user_reads)) == sorted([ALICE, BOB]), "one read per recorder"
    assert clock.settings_reads == 1, "one case-opening switch read for the batch"
    assert phases["decide_related"] < 1.0
    # Before #6221 slice 2: 25 queries and 25 user reads, 6.25 s on the same costs.


async def test_each_row_gets_the_others_of_its_subject_its_recorder_may_read(clock: SimpleNamespace) -> None:
    rows = [_row(n) for n in range(25)]
    db = _Db(clock, rows)
    await store._decide_again(db, rows, now=NOW, isolate=True, prefetched=True)  # type: ignore[arg-type]

    for row, seen in zip(rows, clock.related_seen, strict=True):
        # A non-administrator recorder reads only their own signals on the subject, never the row itself.
        expected = sorted(
            str(o.id)
            for o in rows
            if o is not row and o.subject_ref == row.subject_ref and o.recorded_by == row.recorded_by
        )
        assert seen == expected


async def test_a_system_row_reads_every_signal_of_its_subject(clock: SimpleNamespace) -> None:
    rows = [_row(n) for n in range(10)]
    rows[0].recorded_by = "system"
    db = _Db(clock, rows)
    await store._decide_again(db, rows, now=NOW, isolate=True, prefetched=True)  # type: ignore[arg-type]

    expected = sorted(str(o.id) for o in rows[1:] if o.subject_ref == rows[0].subject_ref)
    assert clock.related_seen[0] == expected
    # Two reading rules in the batch: one query each, never one per row.
    assert len(db.queries) == 2


async def test_outside_a_batch_each_call_reads_as_before(clock: SimpleNamespace) -> None:
    rows = [_row(n) for n in range(3)]
    db = _Db(clock, rows)
    for row in rows:
        await store.related_signals(db, row)  # type: ignore[arg-type]
    assert len(db.queries) == 3 and len(db.user_reads) == 3
    for _ in range(2):
        assert await ctem_case_opening.is_on(db, "cyber")  # type: ignore[arg-type]
    assert clock.settings_reads == 2


async def test_a_checkpoint_reads_the_switch_again(clock: SimpleNamespace) -> None:
    commits: list[dict[str, int]] = []

    async def _checkpoint(counts: dict[str, int]) -> None:
        commits.append(counts)

    rows = [_row(n) for n in range(store.DECIDE_CHECKPOINT_ROWS + 2)]
    db = _Db(clock, rows)
    await store._decide_again(db, rows, now=NOW, isolate=True, prefetched=True, checkpoint=_checkpoint)  # type: ignore[arg-type]

    assert commits, "the batch committed at its checkpoint"
    # A pause an administrator commits during the batch is seen from the next checkpoint on.
    assert clock.settings_reads == 1 + len(commits)
