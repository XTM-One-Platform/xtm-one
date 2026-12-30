# SPDX-License-Identifier: Apache-2.0
"""A signal held ``score_missing`` has its scores read again on schedule once its hold is a day old (#6320).

``missing_score`` ``hold`` keeps a vulnerability signal on the watchlist "for validation" until a
score is read. Nothing else re-read it: the scope rechecks skip that reason, and the OpenCTI update
that scores a CVE sights the vulnerability's signal, never the ``has`` relationship signal keyed on
the CVE.

#6320 reopen: inside the case sweep the recheck took every row through the gate and decided 0 or 1
of 200 rows a run. It is a pass of its own now: the scores of the batch are read first, in bulk, the
rows still unscored go to the back of the queue in one write, and only the others reach the gate.
"""

from __future__ import annotations

import inspect
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import cve_software as cve
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization.profile import PrioritizationPolicy

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
ORG = uuid.uuid4()
POLICY = PrioritizationPolicy(cvss_min=7.0, epss_min=0.05)


def _sql(clauses: tuple[Any, ...]) -> str:
    from sqlalchemy import and_

    return str(and_(*clauses).compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _facts(ref: str = "CVE-2026-1000", **kw: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability", lens="cyber", subject_kind="vulnerability", subject_ref=ref, **kw
    )


def _row(ref: str, reader: Any = "reader") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=ORG,
        state="watchlist",
        ref=ref,
        reader=reader,
        recorded_by="no user",
        updated_at=None,
    )


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.info: dict[Any, Any] = {}
        self.statements: list[Any] = []
        self.commits = 0

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self.rows)

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """OpenCTI's score nodes per CVE, OpenCRQ's per CVE, and what the gate was given."""
    state: dict[str, Any] = {"nodes": {}, "crq": {}, "asked": [], "crq_asked": [], "gate": [], "late": False}

    async def scores(_db: Any, reader: Any, cves: list[str], **_kw: Any) -> Any:
        state["asked"].append((reader, list(cves)))
        if reader is None:
            return {}, cve.LOOKUP_NO_READER, False
        found = {c: state["nodes"].get(c, []) for c in cves if state["nodes"].get(c) != "no answer"}
        return found, (cve.LOOKUP_READ if found else cve.LOOKUP_FAILED), state["late"]

    async def opencrq(db: Any, *, user_id: Any, cves: list[str]) -> Any:
        state["crq_asked"].append(list(cves))
        if state["crq"] is None:
            return (None, None), "OpenCRQ not read: no connection"
        for c in cves:
            if c in state["crq"]:
                store._session_put(db, ("opencrq_cve", user_id, c), state["crq"][c])
        return (None, None), gate.LOOKUP_READ

    async def decide_again(_db: Any, rows: list[Any], **kw: Any) -> dict[str, int]:
        state["gate"].append(([row.ref for row in rows], kw))
        return {"confirmed": len(rows)}

    async def profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(prioritization_policy=POLICY)

    async def fallback(_db: Any) -> str:
        return "reader"

    monkeypatch.setattr(cve, "scores_bulk", scores)
    monkeypatch.setattr(store, "read_opencrq_scores", opencrq)
    monkeypatch.setattr(store, "_decide_again", decide_again)
    monkeypatch.setattr(store, "_profile", profile)
    monkeypatch.setattr(store, "default_scenario_reader", fallback)
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.ref))
    monkeypatch.setattr(store, "scenario_reader", lambda row, _fallback: row.reader)
    return state


def _node(cvss: float | None = None, epss: float | None = None, kev: bool = False, v4: float | None = None) -> Any:
    return {
        "x_opencti_cvss_base_score": cvss,
        "x_opencti_cvss_v4_base_score": v4,
        "x_opencti_epss_score": epss,
        "x_opencti_cisa_kev": kev,
    }


def test_selection_is_every_score_missing_vulnerability_hold_older_than_the_cutoff() -> None:
    sql = _sql(store.score_missing_due_filter(NOW - store.SCORE_MISSING_RECHECK_AFTER))
    assert "'watchlist'" in sql
    assert "'score_missing'" in sql
    assert "'code_flaw'" in sql and "'new_vulnerability'" in sql
    # #6539: on the recheck clock, which a re-sighting never moves.
    assert "coalesce(ctem_signals.gate_attempted_at, ctem_signals.updated_at) <" in sql
    assert "2026-12-19 10:00:00" in sql
    # Every organization: the scheduled pass is not scoped to one.
    assert "organization_id" not in sql


def test_the_scope_rechecks_still_skip_score_missing() -> None:
    """The fix adds a pass; it does not widen the scope recheck (the decision rules are unchanged)."""
    assert store.SCORE_MISSING_CODE not in store.HELD_BY_SCOPE


async def test_only_the_rows_whose_hold_ends_reach_the_gate(world: dict[str, Any]) -> None:
    rows = [_row(f"CVE-2026-{n}") for n in range(1000, 1200)]
    world["nodes"] = {row.ref: [_node(cvss=9.0)] for row in rows}  # an EPSS is still missing
    world["nodes"]["CVE-2026-1007"] = [_node(cvss=9.0, epss=0.4)]
    world["nodes"]["CVE-2026-1150"] = [_node(cvss=5.0)]  # under the CVSS minimum: score_below_policy, no longer held
    world["nodes"]["CVE-2026-1199"] = [_node(kev=True)]
    db = _Db(rows)
    progress = store.LookupRetryProgress()
    out = await store.recheck_score_missing_due(db, now=NOW, batch=200, progress=progress)  # type: ignore[arg-type]
    assert out == {"unscored": 197, "confirmed": 3}
    # One OpenCTI read for the 200 rows, and the row at the end of the batch is reached like the first.
    assert len(world["asked"]) == 1 and len(world["asked"][0][1]) == 200
    assert [refs for refs, _kw in world["gate"]] == [["CVE-2026-1007", "CVE-2026-1150", "CVE-2026-1199"]]
    assert world["gate"][0][1]["isolate"] is True
    assert progress.selected == 200 and progress.committed == out and progress.phases["rows_scored"] == 3
    selected, rotated = db.statements
    sql = str(
        selected.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})  # type: ignore[no-untyped-call]
    )
    assert "LIMIT 200" in sql and "ORDER BY coalesce(ctem_signals.gate_attempted_at" in sql
    # The rows still unscored go to the back of the queue in one write.
    assert str(rotated).startswith("UPDATE ctem_signals SET")
    assert rotated.compile().params["updated_at"] == NOW


async def test_opencrq_fills_what_opencti_left_empty(world: dict[str, Any]) -> None:
    rows = [_row("CVE-2026-1001"), _row("CVE-2026-1002")]
    world["nodes"] = {"CVE-2026-1001": [_node(cvss=9.0)], "CVE-2026-1002": [_node(cvss=9.0)]}
    world["crq"] = {"CVE-2026-1002": {"cvss": 9.0, "epss": 0.2}}
    out = await store.recheck_score_missing_due(_Db(rows), now=NOW, batch=5)  # type: ignore[arg-type]
    assert out == {"unscored": 1, "confirmed": 1}
    assert world["gate"][0][0] == ["CVE-2026-1002"]


async def test_no_opencrq_connection_asks_it_once_and_holds_no_row_back(world: dict[str, Any]) -> None:
    world["crq"] = None
    rows = [_row(f"CVE-2026-{n}") for n in range(1000, 1100)]
    out = await store.recheck_score_missing_due(_Db(rows), now=NOW, batch=100)  # type: ignore[arg-type]
    assert out == {"unscored": 100} and len(world["crq_asked"]) == 1


async def test_a_row_not_read_in_time_keeps_its_place(world: dict[str, Any]) -> None:
    rows = [_row("CVE-2026-1001"), _row("CVE-2026-1002")]
    world["nodes"] = {"CVE-2026-1002": "no answer"}
    world["late"] = True
    db = _Db(rows)
    out = await store.recheck_score_missing_due(db, now=NOW, batch=2)  # type: ignore[arg-type]
    assert out == {"unscored": 1, "deferred": 1}
    assert rows[0].id in db.statements[1].compile().params["id_1"]
    assert rows[1].id not in db.statements[1].compile().params["id_1"]


async def test_rows_nothing_will_answer_never_fill_the_head_of_the_queue(world: dict[str, Any]) -> None:
    # A reader with no OpenCTI access, and a CVE OpenCTI refused while it answered the others.
    rows = [_row("CVE-2026-1001", reader=None), _row("CVE-2026-1002"), _row("CVE-2026-1003")]
    world["nodes"] = {"CVE-2026-1002": "no answer"}
    out = await store.recheck_score_missing_due(_Db(rows), now=NOW, batch=3)  # type: ignore[arg-type]
    assert out == {"unscored": 3}


async def test_an_opencti_that_does_not_answer_moves_nothing(world: dict[str, Any]) -> None:
    rows = [_row("CVE-2026-1001"), _row("CVE-2026-1002")]
    world["nodes"] = {"CVE-2026-1001": "no answer", "CVE-2026-1002": "no answer"}
    db = _Db(rows)
    assert await store.recheck_score_missing_due(db, now=NOW, batch=2) == {"deferred": 2}  # type: ignore[arg-type]
    assert len(db.statements) == 1 and not world["gate"]


async def test_a_backlog_runs_every_cycle_and_an_empty_queue_rests(world: dict[str, Any]) -> None:
    assert store.score_recheck_due()
    await store.recheck_score_missing_due(_Db([_row("CVE-2026-1001"), _row("CVE-2026-1002")]), now=NOW, batch=2)  # type: ignore[arg-type]
    assert store.score_recheck_due()
    assert await store.recheck_score_missing_due(_Db([]), now=NOW, batch=2) == {}  # type: ignore[arg-type]
    assert not store.score_recheck_due()
    assert store._score_recheck_rest[0] == pytest.approx(time.monotonic() + store.SCORE_RECHECK_REST_SECONDS, abs=5)


@pytest.mark.parametrize(
    ("scores", "held"),
    [
        ({}, True),
        ({"cve_cvss": 9.0}, True),
        ({"cve_cvss": 9.0, "cve_epss": 0.4}, False),
        ({"cve_cvss": 9.0, "cve_epss": 0.01}, False),
        ({"cve_cvss": 5.0}, False),
        ({"cve_epss": 0.4}, True),
        ({"cve_kev": True}, False),
    ],
)
def test_the_hold_follows_the_threshold_order_of_the_gate(scores: dict[str, Any], held: bool) -> None:
    assert gate.held_for_missing_score(POLICY, _facts(**scores)) is held
    assert gate.held_for_missing_score(POLICY.model_copy(update={"missing_score": "pass"}), _facts(**scores)) is False


async def test_the_bulk_score_read_answers_every_cve_with_v4_v3_and_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    queries: list[str] = []

    async def graphql(_c: Any, _u: Any, _h: Any, query: str, _variables: Any) -> Any:
        queries.append(query)
        return {"vulnerabilities": {"edges": [{"node": {"name": "CVE-2026-1001", **_node(v4=9.3)}}]}}, None

    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", graphql)
    found = await cve_reads.read_scores_bulk(None, "", {}, ["cve-2026-1001", "CVE-2026-1002"])  # type: ignore[arg-type]
    assert found is not None and set(found) == {"CVE-2026-1001", "CVE-2026-1002"} and found["CVE-2026-1002"] == []
    assert cve_reads.highest_scores(found["CVE-2026-1001"])[0] == 9.3
    # The bulk prefetch of the other passes reads the same versions: a CVE scored in v4 alone read as unscored.
    for query in (*queries, cve_reads._OCTI_VULNS_BULK):
        for field in ("x_opencti_cvss_v4_base_score", "x_opencti_cvss_base_score", "x_opencti_cvss_v2_base_score"):
            assert field in query


async def test_the_bulk_score_read_keeps_the_round_trips_answered_before_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    async def access(*_a: Any, **_kw: Any) -> Any:
        return "https://octi", {}

    async def read(_client: Any, _url: str, _headers: Any, cves: list[str]) -> Any:
        if cves[0] != "CVE-0":
            await asyncio.sleep(30)
        return {c: [] for c in cves}

    monkeypatch.setattr(cve, "opencti_access", access)
    monkeypatch.setattr("app.integrations.providers.opencti.capabilities.attach_probe", lambda h, _u: h)
    monkeypatch.setattr(cve_reads, "read_scores_bulk", read)
    cves = [f"CVE-{n}" for n in range(cve.BULK_CVES * 2)]
    with cve.read_deadline(time.monotonic() + 0.2):
        found, how, late = await cve.scores_bulk(None, uuid.uuid4(), cves)  # type: ignore[arg-type]
    assert set(found) == set(cves[: cve.BULK_CVES]) and how == cve.LOOKUP_READ and late is True


def test_the_recheck_is_a_tracked_pass_of_its_own_on_the_kept_gate_reads() -> None:
    assert "recheck_score_missing_due" not in inspect.getsource(passes._case_sweep)
    source = inspect.getsource(passes._score_recheck)
    assert "_decide_within(" in source and '"score_recheck"' in source
    names = [name for name, _call in passes.PASSES]
    assert names.index("score recheck") > names.index("case sweep")
    assert "score_recheck" in ctem_pass_runs.PASS_NAMES and "score_recheck" in ctem_pass_runs.DECIDE_PASSES
    assert ctem_pass_runs.score_recheck_settings()["recheck_after_hours"] == 24
