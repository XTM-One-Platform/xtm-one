# SPDX-License-Identifier: Apache-2.0

"""#6221: the OpenCRQ CVE score read keeps its connection, tenant and per-CVE answers for the session.

On ctem.one the per-row OpenCRQ fallback was half of the new-signal recheck's prefetch: every row resolved the
connection, listed the tenants and read each CVE again. The answers must stay the same.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest

from app.services import ctem_scope_gate as gate
from app.services import ctem_scope_gate_store as store

READER = uuid.UUID("00000000-0000-0000-0000-000000006221")
OTHER = uuid.UUID("00000000-0000-0000-0000-000000006222")


class _Db:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {}


@pytest.fixture
def opencrq(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from app.integrations.providers.opencrq import _common
    from app.services.inventory import opencrq_primary_assets

    state: dict[str, Any] = {
        "connections": 0,
        "tenants": 0,
        "cves": [],
        "rows": {"CVE-1": {"cvss": 7.5, "epss": "0.2"}, "CVE-2": {"cvss": None, "epss": 0.6}, "CVE-4": {"cvss": 9.8}},
        "connection": ("https://crq.example", {}),
        "tenant_error": None,
    }

    async def connection(db: Any, user_id: str) -> Any:
        state["connections"] += 1
        return state["connection"]

    async def tenant(base_url: str, headers: Any, tenant_id: str, **kw: Any) -> tuple[Any, Any]:
        state["tenants"] += 1
        return (None, state["tenant_error"]) if state["tenant_error"] else ("t1", None)

    async def trpc(
        base_url: str, headers: Any, procedure: str, action: str, *, input: Any = None, tenant_id: str = "", **kw: Any
    ) -> tuple[Any, str | None]:
        assert procedure == "cve.getInfo" and tenant_id == "t1"
        cve = input["cveId"]
        state["cves"].append(cve)
        return (state["rows"][cve], None) if cve in state["rows"] else (None, "not found")

    monkeypatch.setattr(opencrq_primary_assets, "_opencrq_connection", connection)
    monkeypatch.setattr(_common, "_resolve_tenant", tenant)
    monkeypatch.setattr(_common, "_trpc", trpc)
    return state


@pytest.mark.asyncio
async def test_rows_share_the_connection_tenant_and_each_cve_answer(opencrq: dict[str, Any]) -> None:
    db: Any = _Db()
    first = await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1", "CVE-2", "CVE-3"])
    second = await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-2", "CVE-4"])
    third = await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1", "CVE-2"])
    # Same answers as one uncached read each: the highest CVSS and EPSS of the CVEs OpenCRQ knows.
    assert first == ((7.5, 0.6), gate.LOOKUP_READ)
    assert second == ((9.8, 0.6), gate.LOOKUP_READ)
    assert third == ((7.5, 0.6), gate.LOOKUP_READ)
    assert opencrq["connections"] == 1 and opencrq["tenants"] == 1
    # CVE-3 is unknown to OpenCRQ: never kept, read again by the next row naming it.
    assert opencrq["cves"] == ["CVE-1", "CVE-2", "CVE-3", "CVE-4"]
    await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-3"])
    assert opencrq["cves"][-1] == "CVE-3" and opencrq["tenants"] == 1


@pytest.mark.asyncio
async def test_the_cache_is_per_reader_and_per_session(opencrq: dict[str, Any]) -> None:
    db: Any = _Db()
    await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1"])
    await store.read_opencrq_scores(db, user_id=OTHER, cves=["CVE-1"])
    assert opencrq["connections"] == 2 and opencrq["cves"] == ["CVE-1", "CVE-1"]
    fresh: Any = _Db()
    await store.read_opencrq_scores(fresh, user_id=READER, cves=["CVE-1"])
    assert opencrq["connections"] == 3 and opencrq["cves"] == ["CVE-1", "CVE-1", "CVE-1"]


@pytest.mark.asyncio
async def test_a_failed_connection_or_tenant_is_never_kept(opencrq: dict[str, Any]) -> None:
    db: Any = _Db()
    opencrq["connection"] = "no company-managed OpenCRQ integration is registered"
    found, how = await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1"])
    assert found == (None, None) and how.startswith("OpenCRQ not read: no company-managed")
    opencrq["connection"] = ("https://crq.example", {})
    opencrq["tenant_error"] = "Error: tenants down"
    found, how = await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1"])
    assert found == (None, None) and how == "OpenCRQ not read: Error: tenants down"
    opencrq["tenant_error"] = None
    assert await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1"]) == ((7.5, 0.2), gate.LOOKUP_READ)
    assert opencrq["connections"] == 2 and opencrq["tenants"] == 2


@pytest.mark.asyncio
async def test_prepare_timings_name_the_opencrq_steps(opencrq: dict[str, Any]) -> None:
    timings: dict[str, float] = {}
    token = store._PREPARE_TIMINGS.set(timings)
    try:
        db: Any = _Db()
        await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1"])
    finally:
        store._PREPARE_TIMINGS.reset(token)
    assert {"opencrq_connection", "opencrq_tenant", "opencrq_cves"} <= set(timings)


@pytest.mark.asyncio
async def test_twenty_five_rows_cost_one_connection_and_one_read_per_cve(
    opencrq: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The performance gate of #6221: a 25-row batch on 5 CVEs with a 20 ms OpenCRQ costs 5 reads, not 25 x 3."""
    import asyncio

    from app.integrations.providers.opencrq import _common

    calls: list[str] = []

    async def slow(
        base_url: str, headers: Any, procedure: str, action: str, *, input: Any = None, tenant_id: str = "", **kw: Any
    ) -> tuple[Any, str | None]:
        await asyncio.sleep(0.02)
        calls.append(input["cveId"])
        return {"cvss": 5.0, "epss": 0.1}, None

    monkeypatch.setattr(_common, "_trpc", slow)
    db: Any = _Db()
    started = time.monotonic()
    for index in range(25):
        await store.read_opencrq_scores(db, user_id=READER, cves=[f"CVE-{index % 5}", f"CVE-{(index + 1) % 5}"])
    elapsed = time.monotonic() - started
    assert sorted(calls) == [f"CVE-{n}" for n in range(5)]
    assert opencrq["connections"] == 1 and opencrq["tenants"] == 1
    assert elapsed < 0.5
