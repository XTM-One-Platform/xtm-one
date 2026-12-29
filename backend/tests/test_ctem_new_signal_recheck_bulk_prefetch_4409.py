# SPDX-License-Identifier: Apache-2.0

"""#4409 fourth reopen: on faed60e each ``new_signal_recheck`` prefetch spent its 15 s window on one row.

Every row took its own OpenCTI credential lookup and 2-4 calls. The prefetch now reads the CVE software
and scores of all its rows first, in round trips of ``BULK_CVES`` CVEs run by a bounded pool, and seeds
each row's cache key, so the per-row reads that follow are cache hits.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import cve_software as cve
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store


def _facts(n: int) -> gate.SignalFacts:
    ref = f"CVE-2026-{n:04d}"
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=ref,
        source_provider="opencti",
        evidence={"cve": ref},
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


async def test_bulk_reads_finish_well_under_one_read_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    # N rows whose OpenCTI read takes T each: the reads go out batched and concurrently, never N x T.
    rows_n, per_read = 200, 0.05
    calls: list[int] = []

    async def _creds(*_a: Any, **_kw: Any) -> tuple[str, dict[str, str]]:
        return "https://octi", {}

    async def _bulk(_client: Any, _url: str, _headers: Any, cves: list[str]) -> dict[str, Any]:
        calls.append(len(cves))
        await asyncio.sleep(per_read)
        return {c.upper(): ([f"soft-{c}"], [{"x_opencti_cvss_base_score": 9.8}]) for c in cves}

    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(cve_reads, "read_cves_bulk", _bulk)
    monkeypatch.setattr("app.integrations.providers.opencti.capabilities.attach_probe", lambda h, _u: h)
    rows = [SimpleNamespace(id=f"row-{n}", organization_id="org", state="new", n=n) for n in range(rows_n)]
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")

    async def _fallback(_db: Any) -> str:
        return "reader"

    monkeypatch.setattr(store, "default_scenario_reader", _fallback)
    db = _Session()
    started = time.monotonic()
    seeded = await store._prefetch_cves_bulk(
        db, rows, profiles=None, release=False, deadline=time.monotonic() + 10, states=("new",)
    )
    spent = time.monotonic() - started
    assert seeded == rows_n
    assert spent < rows_n * per_read / 10
    assert len(calls) == -(-rows_n // cve.BULK_CVES) and max(calls) <= cve.BULK_CVES
    # Each row's per-row read is now a cache hit under the key _with_cve_software reads.
    hit = store._session_hit(db, ("cve_software", "reader", ("CVE-2026-0007",)))
    assert hit == (("soft-CVE-2026-0007",), gate.LOOKUP_READ)


async def test_a_cve_opencti_did_not_answer_is_left_to_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _bulk(_db: Any, _reader: Any, cves: list[str], **_kw: Any) -> tuple[dict[str, Any], str]:
        return {c: ([], []) for c in cves if c != "CVE-2026-0001"}, cve.LOOKUP_READ

    async def _fallback(_db: Any) -> str:
        return "reader"

    monkeypatch.setattr(cve, "cves_bulk", _bulk)
    monkeypatch.setattr(store, "default_scenario_reader", _fallback)
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    rows = [SimpleNamespace(id=f"row-{n}", organization_id="org", state="new", n=n) for n in range(3)]
    db = _Session()
    seeded = await store._prefetch_cves_bulk(db, rows, profiles=None, release=False, deadline=None, states=("new",))
    assert seeded == 2
    assert store._session_hit(db, ("cve_software", "reader", ("CVE-2026-0001",))) is None
    assert store._session_hit(db, ("cve_software", "reader", ("CVE-2026-0002",))) == ((), gate.LOOKUP_READ)


async def test_a_full_relation_page_leaves_only_the_cut_cve_to_the_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    # #5972: the full page no longer drops the round trip; the CVE whose re-read is over the cap keeps its
    # scores and answers no software (None), so only its rows read it one by one.
    node = {"id": "v1", "name": "CVE-2026-0001", "x_opencti_cvss_base_score": 9.8}
    answers = iter(
        [
            ({"vulnerabilities": {"edges": [{"node": node}]}}, None),
            ({"stixCoreRelationships": {"edges": [{"node": {}}] * cve_reads.MAX_RELATIONS}}, None),
            ({"stixCoreRelationships": {"edges": [{"node": {}}] * (cve_reads.MAX_RELATIONS + 1)}}, None),
        ]
    )

    async def _graphql(*_a: Any, **_kw: Any) -> Any:
        return next(answers)

    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", _graphql)
    found = await cve_reads.read_cves_bulk(None, "", {}, ["CVE-2026-0001"])  # type: ignore[arg-type]
    assert found == {"CVE-2026-0001": (None, [node])}
