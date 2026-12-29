# SPDX-License-Identifier: Apache-2.0

"""#6221 slice 4: the bulk CVE software read gets its own budget, pages full answers, and counts the deadline apart.

On ctem.one, 270 bulk reads in 24 h never started ("the pass deadline has passed") and the timeouts read
"after 0.0s" to "after 1.0s" while OpenCTI answers in 0.3-1.5 s: the read had only what was left of the pass.
451 bulk answers filled their relations page (Windows CVEs carry one Software per build) and fell back to one
read per CVE. The read now has its own budget (``bulk_read_cap``), a full page is read on by cursor, an
answered CVE serves every later read of the process, and "not read, deadline passed" is counted apart from
"OpenCTI timed out".
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import cve_software as cve
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store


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


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Session:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {}

    def begin_nested(self) -> _Nested:
        return _Nested()

    def in_nested_transaction(self) -> bool:
        return False


def _wire(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _creds(*_a: Any, **_kw: Any) -> tuple[str, dict[str, str]]:
        return "https://octi", {}

    async def _fallback(_db: Any) -> str:
        return "reader"

    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr("app.integrations.providers.opencti.capabilities.attach_probe", lambda h, _u: h)
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(store, "default_scenario_reader", _fallback)


def _rows(ns: list[int]) -> list[Any]:
    return [SimpleNamespace(id=f"row-{n}", organization_id="org", state="new", n=n) for n in ns]


async def test_a_bulk_read_started_with_no_time_left_still_gets_its_own_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch)
    given: list[float | None] = []

    async def _bulk(_client: Any, _url: str, _headers: Any, cves: list[str]) -> dict[str, Any]:
        given.append(cve.read_timeout())
        return {c.upper(): ([f"soft-{c}"], []) for c in cves}

    monkeypatch.setattr(cve_reads, "read_cves_bulk", _bulk)
    stats: dict[str, float] = {}
    # The pass deadline is now: before #6221 the read was never started ("the pass deadline has passed").
    seeded = await store._prefetch_cves_bulk(
        _Session(), _rows([1, 2]), profiles=None, release=False, deadline=time.monotonic(), states=("new",), stats=stats
    )
    assert seeded == 2
    assert given and given[0] is not None
    assert given[0] == pytest.approx(store.bulk_read_cap(store.BULK_LANE_LOOKUP), abs=0.5)
    assert "bulk_not_read_deadline" not in stats and "bulk_timeouts" not in stats


async def test_a_full_bulk_answer_is_paged_with_no_per_cve_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # 2 CVEs, 3,800 relations on the first (a Windows CVE): the first page is full, the rest is read by cursor.
    heavy, light = _ref(1), _ref(2)
    relations = [{"node": {"from": {"name": f"win-{i}"}, "to": {"name": heavy}}} for i in range(3800)]
    relations.append({"node": {"from": {"name": "nginx"}, "to": {"name": light}}})
    calls: list[tuple[str, Any]] = []

    async def _graphql(_c: Any, _u: Any, _h: Any, query: str, variables: dict[str, Any]) -> Any:
        if "CtemGateCveBulk" in query:
            calls.append(("vulnerabilities", None))
            nodes = [{"id": heavy.lower(), "name": heavy}, {"id": light.lower(), "name": light}]
            return {"vulnerabilities": {"edges": [{"node": n} for n in nodes]}}, None
        calls.append(("has", (sorted(variables["to"]), variables["first"], variables.get("after"))))
        start = int(variables.get("after") or 0)
        page = relations[start : start + variables["first"]]
        end = start + len(page)
        info = {"hasNextPage": end < len(relations), "endCursor": str(end)}
        return {"stixCoreRelationships": {"pageInfo": info, "edges": page}}, None

    monkeypatch.setattr(cve_reads, "MAX_RELATIONS", 200)
    monkeypatch.setattr(cve_reads, "BULK_MAX_RELATIONS", 400)
    monkeypatch.setattr(cve_reads, "BULK_PAGE_RELATIONS", 1000)
    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", _graphql)
    found = await cve_reads.read_cves_bulk(None, "", {}, [heavy, light])  # type: ignore[arg-type]
    assert found is not None
    assert found[heavy][0] is not None and len(found[heavy][0]) == 3800
    assert found[light][0] == ["nginx"]
    has = [args for kind, args in calls if kind == "has"]
    # Every relation read went to both CVEs at once: never one read per CVE.
    assert all(to == [heavy.lower(), light.lower()] for to, _first, _after in has)
    assert len(has) == 1 + 4  # 400, then 1000 x 4 pages for the 3,401 left


async def test_an_answer_without_page_information_keeps_the_per_cve_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _graphql(_c: Any, _u: Any, _h: Any, query: str, variables: dict[str, Any]) -> Any:
        if "CtemGateCveBulk" in query:
            return {"vulnerabilities": {"edges": [{"node": {"id": "a", "name": "CVE-1"}}]}}, None
        if variables["first"] > cve_reads.MAX_RELATIONS + 1:
            return {"stixCoreRelationships": {"edges": [{"node": {}}] * variables["first"]}}, None
        return {
            "stixCoreRelationships": {"edges": [{"node": {"from": {"name": "nginx"}, "to": {"name": "CVE-1"}}}]}
        }, None

    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", _graphql)
    found = await cve_reads.read_cves_bulk(None, "", {}, ["CVE-1"])  # type: ignore[arg-type]
    assert found == {"CVE-1": (["nginx"], [{"id": "a", "name": "CVE-1"}])}


async def test_two_signals_of_one_cve_in_two_passes_cause_one_opencti_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch)
    asked: list[list[str]] = []

    async def _bulk(_client: Any, _url: str, _headers: Any, cves: list[str]) -> dict[str, Any]:
        asked.append(list(cves))
        return {c.upper(): ([f"soft-{c}"], [{"x_opencti_cvss_base_score": 9.8}]) for c in cves}

    monkeypatch.setattr(cve_reads, "read_cves_bulk", _bulk)
    first, second = _Session(), _Session()
    stats: dict[str, float] = {}
    for db in (first, second):
        # Two passes, each in its own session and outside any shared_reads block.
        await store._prefetch_cves_bulk(
            db,
            _rows([7]),
            profiles=None,
            release=False,
            deadline=time.monotonic() + 10,
            states=("new",),
            stats=stats,
        )
    assert asked == [[_ref(7)]]
    assert stats["bulk_cves_cached"] == 1 and stats["bulk_cves_answered"] == 1
    hit = store._session_hit(second, ("cve_software", "reader", (_ref(7),)))
    assert hit == ((f"soft-{_ref(7)}",), gate.LOOKUP_READ)


async def test_a_cached_cve_expires_and_a_cut_cve_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    cve._keep_cves("reader", {"CVE-1": (["nginx"], []), "CVE-2": (None, [{"id": "b"}])})
    assert set(cve._cached_cves("reader", ["CVE-1", "CVE-2"])) == {"CVE-1"}
    assert cve._cached_cves("other-reader", ["CVE-1"]) == {}
    monkeypatch.setattr(cve, "CVE_CACHE_SECONDS", 0.0)
    assert cve._cached_cves("reader", ["CVE-1"]) == {}


async def test_the_outcome_counts_deadline_and_timeout_separately(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch)

    async def _slow(_client: Any, _url: str, _headers: Any, cves: list[str]) -> dict[str, Any]:
        import asyncio

        await asyncio.sleep(1.0)
        return {}

    monkeypatch.setattr(cve_reads, "read_cves_bulk", _slow)
    stats: dict[str, float] = {}
    # A deadline already passed: OpenCTI is never asked.
    with cve.read_deadline(time.monotonic() - 1):
        answer, how = await cve.cves_bulk(None, "reader", ["CVE-1"], stats=stats)  # type: ignore[arg-type]
    assert answer == {} and how == cve.LOOKUP_NOT_READ
    assert stats["bulk_not_read_deadline"] == 1 and "bulk_timeouts" not in stats
    # OpenCTI asked and too slow: a timeout, never a deadline.
    with cve.read_deadline(time.monotonic() + 0.1):
        answer, how = await cve.cves_bulk(None, "reader", ["CVE-1"], stats=stats)  # type: ignore[arg-type]
    assert answer == {} and how == cve.LOOKUP_FAILED
    assert stats["bulk_timeouts"] == 1 and stats["bulk_not_read_deadline"] == 1
    assert store.BULK_UNANSWERED[cve.LOOKUP_NOT_READ] == "not_read_deadline"
    assert store.BULK_UNANSWERED[cve.LOOKUP_FAILED] == "failed"
