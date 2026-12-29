# SPDX-License-Identifier: Apache-2.0

"""#4409 fifth reopen: on 0455c28 the bulk CVE prefetch was live and each pass still prepared one row.

The pass phases did not say whether the bulk read was reached, answered or cut, so the prefetch
now reports its figures (``bulk_*``), and the resolve no longer scans every inventory reacher per
software reference: :meth:`PrimaryAssetIndex._matching` reads only the reachers a reference runs
or a subject key names, the same answer as the full scan.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import cve_software as cve
from app.services.ctem.assets.primary_assets import Link, PrimaryAssetIndex, Reacher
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


async def test_the_bulk_prefetch_reports_what_it_asked_and_what_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _creds(*_a: Any, **_kw: Any) -> tuple[str, dict[str, str]]:
        return "https://octi", {}

    async def _bulk(_client: Any, _url: str, _headers: Any, cves: list[str]) -> dict[str, Any]:
        return {c.upper(): ([], []) for c in cves}

    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(cve_reads, "read_cves_bulk", _bulk)
    monkeypatch.setattr("app.integrations.providers.opencti.capabilities.attach_probe", lambda h, _u: h)
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")

    async def _fallback(_db: Any) -> str:
        return "reader"

    monkeypatch.setattr(store, "default_scenario_reader", _fallback)
    rows = [SimpleNamespace(id=f"row-{n}", organization_id="org", state="new", n=n) for n in range(120)]
    stats: dict[str, float] = {}
    seeded = await store._prefetch_cves_bulk(
        _Session(), rows, profiles=None, release=False, deadline=time.monotonic() + 10, states=("new",), stats=stats
    )
    assert seeded == 120
    assert stats["bulk_keys"] == 120 and stats["bulk_keys_seeded"] == 120
    assert stats["bulk_cves_requested"] == 120 and stats["bulk_cves_answered"] == 120
    assert stats["bulk_round_trips"] == stats["bulk_round_trips_answered"] == -(-120 // cve.BULK_CVES)
    assert "bulk_elapsed" in stats and "bulk_credentials" in stats


async def test_a_window_spent_by_the_credential_lookup_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def _creds(*_a: Any, **_kw: Any) -> tuple[str, dict[str, str]]:
        time.sleep(0.06)
        return "https://octi", {}

    async def _bulk(_client: Any, _url: str, _headers: Any, cves: list[str]) -> dict[str, Any]:
        calls.append(len(cves))
        return {}

    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(cve_reads, "read_cves_bulk", _bulk)
    stats: dict[str, float] = {}
    with cve.read_deadline(time.monotonic() + 0.05):
        answer, how = await cve.cves_bulk(None, "reader", ["CVE-2026-0001"], stats=stats)  # type: ignore[arg-type]
    # #6221: OpenCTI was never asked: the deadline is counted, never an OpenCTI timeout.
    assert answer == {} and how == cve.LOOKUP_NOT_READ and not calls
    assert stats["bulk_not_read_deadline"] == 1 and "bulk_timeouts" not in stats


def _index(n: int) -> PrimaryAssetIndex:
    reachers = []
    for i in range(n):
        products = {"nginx": "nginx"} if i % 50 == 0 else {f"tool-{i}": f"Tool {i}"}
        link = (Link("pa", "inventory"), "asset", f"host-{i}")
        reachers.append(Reacher(name=f"host-{i}", keys={f"host-{i}"}, products=products, links=[link]))
    return PrimaryAssetIndex(loaded=True, reachers=reachers)


def test_matching_reads_only_the_reachers_a_reference_or_key_names() -> None:
    index = _index(1000)
    found = index._matching(["nginx"], ["host-7"])
    assert [r.name for r, _ in found] == ["host-0", "host-7"] + [f"host-{i}" for i in range(50, 1000, 50)]
    named = {r.name: matched for r, matched in found}
    assert named["host-7"] == "" and named["host-50"] == "nginx"
    assert [r.name for r, _ in index._matching(["nginx"], ["host-7"], keys_only=True)] == ["host-7"]
    assert index._matching(["unknown-product"], []) == []


def test_matching_keeps_the_reacher_order_of_the_full_scan() -> None:
    index = _index(300)
    names = [r.name for r, _ in index._matching(["nginx"], ["host-299", "host-3"])]
    assert names == sorted(names, key=lambda name: int(name.split("-")[1]))


def test_the_inventory_key_union_is_built_once() -> None:
    index = _index(10)
    first = index.all_keys()
    assert first == frozenset(f"host-{i}" for i in range(10))
    assert index.all_keys() is first
