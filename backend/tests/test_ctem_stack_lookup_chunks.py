"""The OpenCTI stack lookups stay under Elasticsearch's clause limit (#1811).

A synced software inventory holds tens of thousands of rows: one OR filter
carrying every name and CPE made OpenCTI answer ``too_many_clauses`` (500) on
the CTEM Cases page. The lookup now goes in batches, and the ``fromId`` list
of the stack vulnerabilities read too.

No DB / network: ``_graphql`` is a fake that refuses any filter over the limit.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest

from app.integrations.providers.opencti import _common as opencti_common
from app.integrations.providers.opencti import stack_reads, vulnerability_reads
from app.services.ctem.cases import cases_source as source

#: The clause limit the fake OpenCTI enforces (a production tenant answered 7182).
CLAUSE_LIMIT = 1024
#: No HTTP client: the fake ``_graphql`` never uses it.
NO_CLIENT = cast(Any, None)

Answer = tuple[dict[str, Any] | None, str | None]


def _big_stack(n: int) -> list[dict[str, str]]:
    return [
        {
            "product": f"product-{i}",
            "vendor": "acme",
            "cpe": f"cpe:2.3:a:acme:product-{i}:1.0",
            "label": f"acme product-{i}",
        }
        for i in range(n)
    ]


class _ClauseLimitedOpenCti:
    """Answers one Software per value, a ``has`` relation per Software, and refuses an oversized filter."""

    def __init__(self) -> None:
        self.vuln_calls: list[int] = []

    async def __call__(
        self, client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict[str, Any]
    ) -> Answer:
        if "stixCyberObservables" in query:
            values = [v for f in variables["filters"]["filters"] for v in f["values"]]
            if len(values) > CLAUSE_LIMIT:
                return None, "too_many_clauses: maxClauseCount is set to 7182"
            key = variables["filters"]["filters"][0]["key"]
            names = [v if key == ["name"] else v.split(":")[4] for v in values]
            offset = int(variables.get("after") or 0)
            chunk = names[offset : offset + variables["first"]]
            nodes = [{"id": f"sw-{n}", "name": n, "vendor": "acme", "cpe": ""} for n in chunk]
            more = offset + len(chunk) < len(names)
            return {
                "stixCyberObservables": {
                    "edges": [{"node": node} for node in nodes],
                    "pageInfo": {"hasNextPage": more, "endCursor": str(offset + len(chunk)) if more else None},
                }
            }, None
        if "CtemCaseStackVulns" in query:
            ids = variables["from"]
            self.vuln_calls.append(len(ids))
            if len(ids) > CLAUSE_LIMIT:
                return None, "too_many_clauses: maxClauseCount is set to 7182"
            rels = [
                {
                    "from": {"id": sw_id},
                    "to": {"id": f"v-{sw_id}", "standard_id": f"vulnerability--{sw_id}", "name": f"CVE-{sw_id}"},
                }
                for sw_id in ids
            ]
            return {"stixCoreRelationships": {"edges": [{"node": r} for r in rels], "pageInfo": {}}}, None
        return {"stixCoreRelationships": {"edges": []}}, None


def test_the_filter_batches_carry_one_key_under_the_chunk() -> None:
    batches = stack_reads._stack_filter_batches(_big_stack(450))
    sizes = [(b["filters"][0]["key"], len(b["filters"][0]["values"])) for b in batches]
    assert sizes == [(["name"], 200), (["name"], 200), (["name"], 50), (["cpe"], 200), (["cpe"], 200), (["cpe"], 50)]
    assert all(b["mode"] == "or" for b in batches)


@pytest.mark.asyncio
async def test_a_fifty_thousand_row_stack_never_sends_an_oversized_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencti_common, "_graphql", _ClauseLimitedOpenCti())
    nodes, complete, err = await stack_reads._read_stack_software(
        NO_CLIENT, "http://octi", {}, stack_reads._OCTI_STACK_SOFTWARE, _big_stack(50_000)
    )
    assert err is None
    # The cap holds and says so: the read is incomplete, never failed.
    assert len(nodes) == stack_reads._STACK_SOFTWARE_CAP and complete is False
    assert len({n["id"] for n in nodes}) == len(nodes)


@pytest.mark.asyncio
async def test_a_stack_larger_than_one_chunk_returns_issues_from_every_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _ClauseLimitedOpenCti()
    monkeypatch.setattr(opencti_common, "_graphql", fake)
    read = await source._read_opencti(NO_CLIENT, "http://octi", {}, _big_stack(450))
    assert read is not None and read.complete is True
    products = {i.product for i in read.issues}
    # The first, a middle and the last product: each in another name chunk.
    assert {"product-0", "product-250", "product-449"} <= products
    assert len(products) == 450
    # The fromId list went in chunks too.
    assert fake.vuln_calls and max(fake.vuln_calls) <= vulnerability_reads._STACK_IDS_CHUNK


@pytest.mark.asyncio
async def test_the_cases_read_of_a_huge_stack_is_incomplete_not_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencti_common, "_graphql", _ClauseLimitedOpenCti())
    read = await source._read_opencti(NO_CLIENT, "http://octi", {}, _big_stack(2_000))
    assert read is not None
    assert read.complete is False and read.issues


@pytest.mark.asyncio
async def test_an_error_on_one_batch_fails_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(
        client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict[str, Any]
    ) -> Answer:
        return None, "OpenCTI: 401"

    monkeypatch.setattr(opencti_common, "_graphql", refuse)
    assert await source._read_opencti(NO_CLIENT, "http://octi", {}, _big_stack(3)) is None


class _Tracked(_ClauseLimitedOpenCti):
    """The clause-limited fake, counting the reads of each kind in flight at once (#4152)."""

    def __init__(self) -> None:
        super().__init__()
        self.live = {"software": 0, "vulns": 0}
        self.peak = {"software": 0, "vulns": 0}

    async def __call__(
        self, client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict[str, Any]
    ) -> Answer:
        kind = "software" if "stixCyberObservables" in query else "vulns" if "CtemCaseStackVulns" in query else ""
        if not kind:
            return await super().__call__(client, base_url, headers, query, variables)
        self.live[kind] += 1
        self.peak[kind] = max(self.peak[kind], self.live[kind])
        try:
            await asyncio.sleep(0.01)
            return await super().__call__(client, base_url, headers, query, variables)
        finally:
            self.live[kind] -= 1


@pytest.mark.asyncio
async def test_the_stack_lookups_and_relation_chunks_run_concurrently_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _Tracked()
    monkeypatch.setattr(opencti_common, "_graphql", fake)
    read = await source._read_opencti(NO_CLIENT, "http://octi", {}, _big_stack(1_000))
    assert read is not None
    # 10 lookup batches (cut at the 500-software cap) and 3 fromId chunks: several in flight,
    # never past the bound (#4152).
    assert 1 < fake.peak["software"] <= source._STACK_READ_CONCURRENCY
    assert 1 < fake.peak["vulns"] <= vulnerability_reads._STACK_VULNS_CONCURRENCY
    assert fake.live == {"software": 0, "vulns": 0}


@pytest.mark.asyncio
async def test_concurrent_relation_chunks_keep_the_chunk_order(monkeypatch: pytest.MonkeyPatch) -> None:
    async def graphql(
        client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict[str, Any]
    ) -> Answer:
        ids = variables["from"]
        # The first chunk answers last: the order must still be the chunk order.
        await asyncio.sleep(0.03 if ids[0] == "sw-0" else 0.0)
        rels = [{"from": {"id": i}, "to": {"id": f"v-{i}"}} for i in ids]
        return {"stixCoreRelationships": {"edges": [{"node": r} for r in rels], "pageInfo": {}}}, None

    monkeypatch.setattr(opencti_common, "_graphql", graphql)
    ids = [f"sw-{i}" for i in range(vulnerability_reads._STACK_IDS_CHUNK * 3)]
    relations, complete, err = await vulnerability_reads._stack_relations(NO_CLIENT, "http://octi", {}, ids)
    assert err is None and complete is True
    assert [r["from"]["id"] for r in relations] == ids


@pytest.mark.asyncio
async def test_an_error_on_one_relation_chunk_fails_and_cancels_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []
    finished: list[str] = []

    async def graphql(
        client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict[str, Any]
    ) -> Answer:
        first = variables["from"][0]
        started.append(first)
        if first == "sw-0":
            return None, "OpenCTI: 500"
        await asyncio.sleep(1)
        finished.append(first)
        return {"stixCoreRelationships": {"edges": [], "pageInfo": {}}}, None

    monkeypatch.setattr(opencti_common, "_graphql", graphql)
    ids = [f"sw-{i}" for i in range(vulnerability_reads._STACK_IDS_CHUNK * 6)]
    relations, complete, err = await vulnerability_reads._stack_relations(NO_CLIENT, "http://octi", {}, ids)
    assert (relations, complete, err) == ([], False, "OpenCTI: 500")
    assert finished == []


@pytest.mark.parametrize(
    ("count", "sizes"),
    [
        (0, []),
        (3, [1, 1, 1]),
        (46, [12, 12, 12, 10]),
        (500, [125, 125, 125, 125]),
        (1_000, [200] * 5),
    ],
)
def test_the_relation_chunks_spread_a_small_stack_over_the_concurrency(count: int, sizes: list[int]) -> None:
    # ctem.one (#4152): 46 matched Software were one fromId chunk whose three pages followed one
    # another; they are now four chunks read at once, never past the clause-safe chunk.
    ids = [f"sw-{i}" for i in range(count)]
    chunks = vulnerability_reads._relation_chunks(ids)
    assert [len(c) for c in chunks] == sizes
    assert [i for c in chunks for i in c] == ids
    assert len(chunks) <= max(
        vulnerability_reads._STACK_VULNS_CONCURRENCY, -(-count // vulnerability_reads._STACK_IDS_CHUNK)
    )


@pytest.mark.asyncio
async def test_a_small_stack_reads_its_relations_in_several_chunks_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Tracked()
    monkeypatch.setattr(opencti_common, "_graphql", fake)
    ids = [f"sw-{i}" for i in range(46)]
    relations, complete, err = await vulnerability_reads._stack_relations(NO_CLIENT, "http://octi", {}, ids)
    assert err is None and complete is True
    assert [r["from"]["id"] for r in relations] == ids
    assert fake.peak["vulns"] == vulnerability_reads._STACK_VULNS_CONCURRENCY


@pytest.mark.asyncio
async def test_the_relation_cap_marks_the_read_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vulnerability_reads, "OCTI_ISSUE_CAP", 250)
    monkeypatch.setattr(opencti_common, "_graphql", _ClauseLimitedOpenCti())
    ids = [f"sw-{i}" for i in range(vulnerability_reads._STACK_IDS_CHUNK * 2)]
    relations, complete, err = await vulnerability_reads._stack_relations(NO_CLIENT, "http://octi", {}, ids)
    assert err is None and complete is False
    assert [r["from"]["id"] for r in relations] == ids[:250]


@pytest.mark.asyncio
async def test_remediations_start_before_the_last_relation_chunk_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4152: the remediations of a chunk are read while the other chunks are still in flight,
    each vulnerability asked once even when several chunks name it."""
    events: list[str] = []
    asked: list[str] = []

    async def graphql(
        client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict[str, Any]
    ) -> Answer:
        if "stixCyberObservables" in query:
            values = [v for f in variables["filters"]["filters"] for v in f["values"]]
            key = variables["filters"]["filters"][0]["key"]
            names = [v if key == ["name"] else v.split(":")[4] for v in values]
            nodes = [{"id": f"sw-{n}", "name": n, "vendor": "acme", "cpe": ""} for n in names]
            return {"stixCyberObservables": {"edges": [{"node": n} for n in nodes], "pageInfo": {}}}, None
        if "CtemCaseStackVulns" in query:
            ids = variables["from"]
            # The chunk of product-0 answers last.
            slow = "sw-product-0" in ids
            await asyncio.sleep(0.05 if slow else 0.0)
            events.append("slow chunk" if slow else "chunk")
            # Every Software has its own vulnerability, and all of them share one more.
            rels = [{"from": {"id": i}, "to": {"id": f"v-{i}", "name": f"CVE-{i}"}} for i in ids]
            rels += [{"from": {"id": i}, "to": {"id": "v-shared", "name": "CVE-shared"}} for i in ids]
            return {"stixCoreRelationships": {"edges": [{"node": r} for r in rels], "pageInfo": {}}}, None
        events.append("remediation")
        asked.extend(variables["to"])
        return {"stixCoreRelationships": {"edges": []}}, None

    monkeypatch.setattr(opencti_common, "_graphql", graphql)
    read = await source._read_opencti(NO_CLIENT, "http://octi", {}, _big_stack(8))
    assert read is not None and read.complete is True
    assert {i.product for i in read.issues} == {f"product-{n}" for n in range(8)}
    assert events.count("chunk") >= 1
    assert events.index("remediation") < events.index("slow chunk")
    # Two reads per batch (courses of action, remediating Software): each vulnerability twice, never more.
    assert sorted(asked) == sorted([f"v-sw-product-{n}" for n in range(8)] * 2 + ["v-shared"] * 2)


class _FakeRedis:
    """The subset of the Redis client the stack lookup cache uses, with no expiry."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


def test_the_stack_lookup_key_is_per_viewer_opencti_and_stack() -> None:
    """#4152: one viewer's lookup never answers another viewer, OpenCTI or stack."""
    stack = _big_stack(3)
    key = source.stack_software_key("u1", "http://octi", stack)
    assert key == source.stack_software_key("u1", "http://octi", list(stack))
    assert key != source.stack_software_key("u2", "http://octi", stack)
    assert key != source.stack_software_key("u1", "http://other", stack)
    assert key != source.stack_software_key("u1", "http://octi", _big_stack(4))


@pytest.mark.asyncio
async def test_a_cached_stack_lookup_is_served_and_a_stale_one_refreshed_in_the_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4152: the stack lookup of a view build answers from the viewer's last one (fresh, or stale
    while the next one is read in the background); the relations are still read live."""
    fake = _ClauseLimitedOpenCti()
    lookups: list[int] = []

    async def graphql(
        client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict[str, Any]
    ) -> Answer:
        if "stixCyberObservables" in query:
            lookups.append(1)
        return await fake(client, base_url, headers, query, variables)

    redis = _FakeRedis()

    async def stack_redis() -> _FakeRedis:
        return redis

    monkeypatch.setattr(opencti_common, "_graphql", graphql)
    monkeypatch.setattr(source, "_stack_redis", stack_redis)
    stack = _big_stack(3)
    key = source.stack_software_key("u1", "http://octi", stack)
    token = source._stack_viewer.set("u1")
    try:
        await _serve_and_refresh(monkeypatch, fake, lookups, redis, stack, key)
    finally:
        source._stack_viewer.reset(token)


async def _serve_and_refresh(
    monkeypatch: pytest.MonkeyPatch,
    fake: _ClauseLimitedOpenCti,
    lookups: list[int],
    redis: _FakeRedis,
    stack: list[dict[str, str]],
    key: str,
) -> None:
    first = await source._read_opencti_live(NO_CLIENT, "http://octi", {}, stack, key)
    assert first is not None and len(first.issues) == 3
    read_once = len(lookups)
    assert read_once >= 1 and f"{key}:fresh" in redis.data

    # Fresh: no lookup, the relations read again.
    relations_before = len(fake.vuln_calls)
    second = await source._read_opencti_live(NO_CLIENT, "http://octi", {}, stack, key)
    assert second is not None and {i.product for i in second.issues} == {i.product for i in first.issues}
    assert len(lookups) == read_once
    assert len(fake.vuln_calls) > relations_before

    # Stale: served at once, refreshed in the background (its own HTTP client, faked out here).
    del redis.data[f"{key}:fresh"]

    class _NoHttp:
        def __init__(self, **_: Any) -> None:
            pass

        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr("app.services.ctem.cases.cases_source.httpx.AsyncClient", _NoHttp)
    third = await source._read_opencti_live(NO_CLIENT, "http://octi", {}, stack, key)
    assert third is not None and len(third.issues) == 3
    # The refresh may already have ended while the relations were read: wait for it if not.
    refresh = source._STACK_SOFTWARE_REFRESHES.get(key)
    if refresh is not None:
        await refresh
    assert len(lookups) == read_once * 2
    assert f"{key}:fresh" in redis.data and f"{key}:lock" not in redis.data


@pytest.mark.asyncio
async def test_a_failed_stack_lookup_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    async def graphql(
        client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict[str, Any]
    ) -> Answer:
        return None, "boom"

    redis = _FakeRedis()

    async def stack_redis() -> _FakeRedis:
        return redis

    monkeypatch.setattr(opencti_common, "_graphql", graphql)
    monkeypatch.setattr(source, "_stack_redis", stack_redis)
    token = source._stack_viewer.set("u1")
    try:
        assert await source._read_opencti(NO_CLIENT, "http://octi", {}, _big_stack(3)) is None
    finally:
        source._stack_viewer.reset(token)
    assert redis.data == {}


@pytest.mark.asyncio
async def test_a_read_outside_a_viewer_source_read_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()

    async def stack_redis() -> _FakeRedis:
        return redis

    monkeypatch.setattr(opencti_common, "_graphql", _ClauseLimitedOpenCti())
    monkeypatch.setattr(source, "_stack_redis", stack_redis)
    read = await source._read_opencti(NO_CLIENT, "http://octi", {}, _big_stack(3))
    assert read is not None and len(read.issues) == 3
    assert redis.data == {}
