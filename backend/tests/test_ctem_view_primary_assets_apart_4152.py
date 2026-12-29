"""The primary asset index of a view build is read beside the product reads (#4152).

On ctem.one a view build read the products (2.8 to 15.6 s) and only then the primary
asset index (1.0 to 2.7 s), which needs no product answer. The index now goes in a
session of its own while the products answer, and the reach waits on that read
instead of a second one.

No DB / network: the product read, the index read and the session are fakes.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session
from app.services.ctem.reporting import cases_view as ctem_cases_view

ORG = uuid.uuid4()
NO_DB = cast(Any, SimpleNamespace(name="request session"))
OWN_DB = SimpleNamespace(name="own session")


def _issue(external_id: str) -> SourceIssue:
    return SourceIssue(source="opencti", external_id=external_id, name="CVE-2026-1", product="acme browser")


def _wire(monkeypatch: pytest.MonkeyPatch, events: list[str], *, products_fail: bool = False) -> None:
    index_started = asyncio.Event()

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def member_ids(_db: Any, **_kw: Any) -> list[str]:
        return ["opencti:a"]

    async def read_open_issues(_db: Any, _user: str, _vertical: str, **_kw: Any) -> source.SourceRead:
        events.append("products start")
        # The index read starts while the products answer, never after them.
        await asyncio.wait_for(index_started.wait(), timeout=2)
        events.append("products end")
        if products_fail:
            raise RuntimeError("product read failed")
        out = source.SourceRead()
        out.issues.append(_issue("a"))
        return out

    async def primary_asset_reach(db: Any, organization_id: Any) -> tuple[Any, dict[str, str]]:
        assert db is OWN_DB, "the index is read in a session of its own"
        assert organization_id == ORG
        events.append("index start")
        index_started.set()
        try:
            await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            events.append("index cancelled")
            raise
        events.append("index end")
        return SimpleNamespace(reachers={"srv-a": object()}), {"payments": "Payments"}

    @asynccontextmanager
    async def open_session() -> Any:
        yield OWN_DB

    def with_primary_assets(issues: Any, _index: Any, names: Any) -> list[SourceIssue]:
        events.append("reach")
        return [replace(i, primary_assets=tuple(names.values())) for i in issues]

    async def no(*_a: Any, **_kw: Any) -> bool:
        return False

    async def no_signals(*_a: Any, **_kw: Any) -> list[SourceIssue]:
        return []

    monkeypatch.setattr("app.services.organizations.get_primary", get_primary)
    monkeypatch.setattr(source.store, "member_ids", member_ids)
    monkeypatch.setattr(source, "read_open_issues", read_open_issues)
    monkeypatch.setattr(source, "_primary_asset_reach", primary_asset_reach)
    monkeypatch.setattr(own_session, "open_session", open_session)
    monkeypatch.setattr(source, "with_primary_assets", with_primary_assets)
    monkeypatch.setattr(source, "_reads_opencrq", no)
    monkeypatch.setattr(source, "_reads_opencti", no)
    monkeypatch.setattr(source, "_reads_openaev", no)
    monkeypatch.setattr(source, "_signal_members", no_signals)


async def test_the_index_is_read_while_the_products_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    _wire(monkeypatch, events)

    view = await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")

    assert events.index("index start") < events.index("products end")
    assert events.count("index start") == 1, "the reach waits on the read already started, never a second one"
    assert view.issues["opencti:a"].primary_assets == ("Payments",)
    assert "opencti:a" in view.open_ids


async def test_a_failed_product_read_cancels_the_index_read(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    _wire(monkeypatch, events, products_fail=True)

    with pytest.raises(RuntimeError, match="product read failed"):
        await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")

    assert "index cancelled" in events
    assert "reach" not in events


async def test_no_product_member_cancels_the_index_read() -> None:
    events: list[str] = []

    async def slow() -> tuple[Any, dict[str, str]]:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            events.append("cancelled")
            raise
        return SimpleNamespace(reachers={}), {}

    reach = asyncio.ensure_future(slow())
    await asyncio.sleep(0)
    signal = SourceIssue(source="signal", external_id="s1", name="CVE-2026-2")

    out = await source._reach_primary_assets(NO_DB, ORG, [signal], reach=reach)

    assert out == [signal]
    assert events == ["cancelled"]
    assert reach.cancelled()


async def test_an_unopened_session_reaches_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def broken() -> Any:
        raise OSError("pool exhausted")
        yield  # pragma: no cover

    monkeypatch.setattr(own_session, "open_session", broken)

    index, names = await source._primary_asset_reach_apart(ORG)

    assert not index.reachers
    assert names == {}
