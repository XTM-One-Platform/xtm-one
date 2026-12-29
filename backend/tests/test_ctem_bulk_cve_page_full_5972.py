# SPDX-License-Identifier: Apache-2.0

"""#5972: a full ``has`` relations page dropped a whole bulk CVE round trip, so lookup_retry decided 0 rows.

One CVE with thousands of related Software filled the page of its round trip of 25 CVEs:
:func:`ctem_cve_software.read_cves_bulk` answered ``None`` for all 25, the pass counted them under
``bulk_unanswered_failed`` (OpenCTI had answered), nothing was seeded, and every row read its CVEs one by one
(8.8 s for the first row): the prefetch window prepared 1 row and the pass decided none. The full page now
keeps the scores and the software of every complete CVE, leaves only the cut CVE to its row (phase
``bulk_software_page_full``), and the lookup retry bounds each row's reads by its row limit.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import cve_software as cve
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 16, 17, 0, tzinfo=UTC)
HEAVY = "CVE-2026-0000"
#: The seconds one uncached per-row OpenCTI read took on the production store (row_elapsed 8.8 s).
ROW_READ_SECONDS = 8.0


def _ref(n: int) -> str:
    return f"CVE-2026-{n:04d}"


def _facts(n: int) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=_ref(n),
        source_provider="opencti",
        evidence={"cve": _ref(n)},
    )


def _opencti(calls: list[tuple[str, int]]) -> Any:
    """An OpenCTI double: every CVE asked is held; :data:`HEAVY` has more ``has`` relations than any page."""

    async def _graphql(_client: Any, _url: str, _headers: Any, query: str, variables: dict[str, Any]) -> Any:
        if "CtemGateCveBulk" in query:
            names = variables["filters"]["filters"][0]["values"]
            nodes = [{"id": name.lower(), "name": name, "x_opencti_cvss_base_score": 7.5} for name in names]
            calls.append(("vulnerabilities", len(names)))
            return {"vulnerabilities": {"edges": [{"node": n} for n in nodes]}}, None
        to, first = variables["to"], variables["first"]
        calls.append(("has", len(to)))
        edges: list[dict[str, Any]] = []
        for node_id in to:
            name = node_id.upper()
            many = 6000 if name == HEAVY else 1
            edges += [{"node": {"from": {"name": f"soft-{name}-{i}"}, "to": {"name": name}}} for i in range(many)]
        return {"stixCoreRelationships": {"edges": edges[:first]}}, None

    return _graphql


@pytest.fixture
def opencti(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    calls: list[tuple[str, int]] = []

    async def _creds(*_a: Any, **_kw: Any) -> tuple[str, dict[str, str]]:
        return "https://octi", {}

    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", _opencti(calls))
    monkeypatch.setattr("app.integrations.providers.opencti.capabilities.attach_probe", lambda h, _u: h)
    return calls


@pytest.fixture(autouse=True)
def _no_old_rule_discard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session double answers every statement with its held rows: no discard of an older rule is looked for."""
    monkeypatch.setattr(store, "_old_rule_discards_rest", [float("inf")])


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    """A session double: the selection answers the rows oldest first, commits are counted."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.info: dict[str, Any] = {}
        self.decided: list[str] = []

    async def execute(self, _statement: Any) -> Any:
        ordered = sorted(self.rows, key=lambda r: r.updated_at)
        return SimpleNamespace(scalars=lambda: iter(ordered))

    def begin_nested(self) -> _Nested:
        return _Nested()

    def in_nested_transaction(self) -> bool:
        return False

    async def commit(self) -> None:
        return None


def _session(rows: list[Any]) -> Any:
    """The session double, typed as the AsyncSession the store takes."""
    return _Db(rows)


def _rows(n: int, state: str = "to_validate") -> list[Any]:
    return [
        SimpleNamespace(
            id=f"row-{i}",
            n=i,
            organization_id="org",
            state=state,
            decision={"incomplete": True, "reason_code": "subject_unresolved", "lookup_attempts": 1},
            updated_at=NOW - timedelta(hours=1, seconds=-i),
            gate_attempted_at=None,
            recorded_by=None,
        )
        for i in range(n)
    ]


def _wire_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _reader(_db: Any) -> str:
        return "reader"

    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(store, "default_scenario_reader", _reader)


async def test_a_full_page_seeds_every_complete_cve_and_names_the_cut_one(
    opencti: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    # The issue's unit acceptance: 25 CVEs in one round trip, one over the page.
    # #6488: on the virtual clock, a runner stall never spends the 5 s bulk read budget.
    _wire_rows(monkeypatch)
    rows = _rows(25)
    db = _session(rows)
    stats: dict[str, float] = {}
    seeded = await store._prefetch_cves_bulk(
        db,
        rows,
        profiles=None,
        release=False,
        deadline=clock.monotonic() + 10,
        states=("to_validate",),
        stats=stats,
    )
    assert seeded == 24 and stats["bulk_keys_seeded"] == 24
    assert stats["bulk_software_page_full"] == 1 and stats["bulk_cves_answered"] == 25
    assert not any(key.startswith("bulk_unanswered") for key in stats)
    hit = store._session_hit(db, ("cve_software", "reader", (_ref(7),)))
    assert hit == ((f"soft-{_ref(7)}-0",), gate.LOOKUP_READ)
    # The heavy CVE is left to its row's own read, never seeded empty.
    assert store._session_hit(db, ("cve_software", "reader", (HEAVY,))) is None
    # One bulk round trip, then one bounded re-read per CVE the full page may have cut.
    assert opencti[:2] == [("vulnerabilities", 25), ("has", 25)] and len(opencti) == 2 + 25


async def test_the_scores_of_the_cut_cve_are_still_seeded(opencti: list[tuple[str, int]], clock: _Clock) -> None:
    answer, how = await cve.cves_bulk(None, "reader", [HEAVY, _ref(1)])  # type: ignore[arg-type]
    assert how == cve.LOOKUP_READ
    assert answer[HEAVY][0] is None and answer[HEAVY][1][0]["x_opencti_cvss_base_score"] == 7.5
    assert answer[_ref(1)][0] == [f"soft-{_ref(1)}-0"]


async def test_a_failed_re_read_costs_only_its_own_cve(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _graphql(_c: Any, _u: Any, _h: Any, query: str, variables: dict[str, Any]) -> Any:
        if "CtemGateCveBulk" in query:
            return {
                "vulnerabilities": {
                    "edges": [{"node": {"id": "a", "name": "CVE-1"}}, {"node": {"id": "b", "name": "CVE-2"}}]
                }
            }, None
        if variables["first"] > cve_reads.MAX_RELATIONS + 1:
            return {"stixCoreRelationships": {"edges": [{"node": {}}] * variables["first"]}}, None
        if variables["to"] == ["a"]:
            raise RuntimeError("connection reset")
        return {
            "stixCoreRelationships": {"edges": [{"node": {"from": {"name": "nginx"}, "to": {"name": "CVE-2"}}}]}
        }, None

    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", _graphql)
    found = await cve_reads.read_cves_bulk(None, "", {}, ["CVE-1", "CVE-2"])  # type: ignore[arg-type]
    assert found is not None
    assert found["CVE-1"][0] is None and found["CVE-2"][0] == ["nginx"]


class _Clock:
    """A virtual monotonic clock: it moves only when a modelled OpenCTI read waits on it (:meth:`wait`).

    The pass's CPU work (the doubles build thousands of relations) costs it nothing, so a loaded CI runner
    never spends the 5 s bulk read budget or the 20 s pass budget on CPU stolen between two rows: the
    merge group run 50641013243 timed the bulk read out after 5.0 s of wall clock and decided 9 rows of 500.
    """

    def __init__(self) -> None:
        self.now = time.monotonic()

    def monotonic(self) -> float:
        return self.now

    async def wait(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        # One loop turn: the timers the move made due (a wait_for past its budget) fire now.
        await asyncio.sleep(0)


@pytest.fixture
async def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """The modules' ``time.monotonic`` and the event loop's ``time()`` (``asyncio.wait_for`` budgets) on one clock."""
    virtual = _Clock()
    fake_time = SimpleNamespace(
        monotonic=virtual.monotonic, time=time.time, perf_counter=time.perf_counter, process_time=time.process_time
    )
    monkeypatch.setattr(cve, "time", fake_time)
    monkeypatch.setattr(store, "time", fake_time)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", virtual.monotonic)
    return virtual


def _per_row_read(db: Any, clock: _Clock) -> Any:
    """The per-row OpenCTI read: a cache hit when the bulk prefetch seeded the row, else the slow read."""

    async def _remote(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        if store._session_hit(db, ("cve_software", "reader", (facts.subject_ref,))) is not None:
            return facts
        left = cve.read_timeout()
        await clock.wait(min(ROW_READ_SECONDS, left or 0.0))
        return facts

    return _remote


def _deciding(db: Any, stamp: list[int]) -> Any:
    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        stamp[0] += 1
        row.decision = {**row.decision, "incomplete": None, "lookup_attempts": row.decision["lookup_attempts"] + 1}
        row.updated_at = NOW + timedelta(seconds=stamp[0])
        db.decided.append(row.id)

    return _evaluate


async def test_lookup_retry_batch_500_budget_20s_decides_the_batch_past_one_heavy_cve(
    opencti: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    # The issue's pass acceptance and Sam's throughput ask: before #5972 the same store prepared 1 row,
    # decided 0 and seeded 0 keys per run (bulk_unanswered_failed 25, prefetch 10.9 s).
    # #6341: the budgets run on the virtual clock (:class:`_Clock`): the seconds measured are the modelled
    # OpenCTI waits alone, never the runner's load.
    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _no_rows_bulk(*_a: Any, **_kw: Any) -> int:
        return 0

    _wire_rows(monkeypatch)
    rows = _rows(500)
    db = _session(rows)
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "_prefetch_rows_bulk", _no_rows_bulk)
    monkeypatch.setattr(store, "_with_remote_software", _per_row_read(db, clock))
    monkeypatch.setattr(store, "evaluate", _deciding(db, [0]))
    monkeypatch.setattr(store, "LOOKUP_RETRY_ROW_SECONDS", 1.0)

    progress = store.LookupRetryProgress()
    started = clock.monotonic()
    run = store.recheck_lookup_failed(db, now=NOW, batch=500, deadline=clock.monotonic() + 20.0, progress=progress)
    counts = await asyncio.wait_for(run, timeout=25)
    spent = clock.monotonic() - started
    phases = progress.phases
    decided = sum(v for k, v in counts.items() if k != "deferred")
    print(  # noqa: T201 - the figures quoted in the PR body
        f"#5972 lookup_retry: decided={decided} deferred={counts.get('deferred', 0)} "
        f"rows_prepared={phases.get('rows_prepared')} bulk_keys_seeded={phases.get('bulk_keys_seeded')} "
        f"bulk_software_page_full={phases.get('bulk_software_page_full')} "
        f"prefetch={phases.get('prefetch')}s run={spent:.2f}s"
    )
    assert decided == 500 and len(db.decided) == 500
    assert phases["rows_prepared"] == 500
    # 20 round trips of 25 CVEs: every key seeded but the heavy CVE's software key.
    assert phases["bulk_keys_seeded"] == 499 and phases["bulk_software_page_full"] == 1
    assert not any(key.startswith("bulk_unanswered") for key in phases)
    # The heavy row's own read was cut at its row limit, never at the 8 s per-row read.
    assert phases["prefetch"] < 5.0 and spent < 10.0


async def test_one_row_read_is_bounded_by_the_row_limit(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    seen: list[float | None] = []

    async def _remote(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        seen.append(cve.read_timeout())
        return facts

    async def _no_bulk(*_a: Any, **_kw: Any) -> int:
        return 0

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "_prefetch_cves_bulk", _no_bulk)
    monkeypatch.setattr(store, "_prefetch_rows_bulk", _no_bulk)
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "_with_remote_software", _remote)
    rows = _rows(2)
    deadline = clock.monotonic() + 10
    prepared = await store.prepare_cve_reads(
        _session(rows),
        rows,
        release=False,
        deadline=deadline,
        states=("to_validate",),
        row_seconds=0.5,
    )
    assert prepared == 2
    assert all(t is not None and t <= 0.5 for t in seen)
    # Without a row limit a row's reads keep the whole pass read deadline.
    seen.clear()
    await store.prepare_cve_reads(
        _session(rows),
        rows,
        release=False,
        deadline=deadline,
        states=("to_validate",),
    )
    assert all(t is not None and t > 5.0 for t in seen)
