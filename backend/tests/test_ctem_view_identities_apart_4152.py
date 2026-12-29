"""The inventory identifier index of a view build is read beside the product reads (#4152).

On ctem.one (1,935 members) the asset identity fold read the inventory's identifier index
after the products and the signals (1.9 to 3.0 s), though it needs no product answer. The
index now goes in a session of their own while the products answer and the fold uses it;
an unreadable index folds as before (the fold reads it itself), and a failed product read
cancels it.

No DB / network: the product read, the index read and the session are fakes.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.assets import case_assets as ctem_case_assets
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_source as source
from app.services.ctem.cases import cases_store as ctem_cases_store
from app.services.ctem.core import own_session
from app.services.ctem.reporting import cases_view as ctem_cases_view
from app.services.inventory import asset_store

ORG = uuid.uuid4()
NO_DB = cast(Any, SimpleNamespace(name="request session"))
OWN_DB = SimpleNamespace(name="own session")
INDEX = SimpleNamespace(name="identifier index")


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    folds: list[Any],
    *,
    products_fail: bool = False,
    index_fails: bool = False,
    over_cap: bool = True,
) -> None:
    index_started = asyncio.Event()
    if not over_cap:
        index_started.set()  # no index read is awaited at or under the lookup cap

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
        out.issues.append(SourceIssue(source="opencti", external_id="a", name="CVE-2026-1"))
        return out

    async def identifier_index(db: Any, organization_id: Any) -> Any:
        assert db is OWN_DB, "the index is read in a session of its own"
        assert organization_id == ORG
        events.append("index start")
        index_started.set()
        try:
            await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            events.append("index cancelled")
            raise
        if index_fails:
            raise RuntimeError("index unreadable")
        events.append("index end")
        return INDEX

    async def no_signals(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    @asynccontextmanager
    async def open_session() -> Any:
        yield OWN_DB

    async def no_reach(*_a: Any, **_kw: Any) -> tuple[Any, dict[str, str]]:
        return SimpleNamespace(reachers=[]), {}

    async def no(*_a: Any, **_kw: Any) -> bool:
        return False

    async def fold_issues(
        db: Any, organization_id: Any, issues: dict[str, Any], *, index: Any = None, **_kw: Any
    ) -> int:
        folds.append(index)
        return 0

    monkeypatch.setattr("app.services.organizations.get_primary", get_primary)
    monkeypatch.setattr(ctem_cases_store, "member_ids", member_ids)
    monkeypatch.setattr(source, "read_open_issues", read_open_issues)
    monkeypatch.setattr(source, "_signal_members", no_signals)
    monkeypatch.setattr(source, "_primary_asset_reach", no_reach)
    monkeypatch.setattr(own_session, "open_session", open_session)
    monkeypatch.setattr(source, "_reads_opencrq", no)
    monkeypatch.setattr(source, "_reads_opencti", no)
    monkeypatch.setattr(source, "_reads_openaev", no)
    monkeypatch.setattr(asset_store, "identifier_index", identifier_index)
    # One member: over a cap of 0, at a cap of 1.
    monkeypatch.setattr(asset_store, "MAX_LOOKUP_KEYS", 0 if over_cap else 1)
    monkeypatch.setattr(ctem_case_assets, "fold_issues", fold_issues)


async def test_the_index_is_read_while_the_products_answer_and_the_fold_uses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    folds: list[Any] = []
    _wire(monkeypatch, events, folds)

    view = await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")

    assert events.index("index start") < events.index("products end")
    assert events.count("index start") == 1
    assert folds == [INDEX]
    assert "opencti:a" in view.issues


async def test_a_case_at_or_under_the_lookup_cap_reads_no_index(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    folds: list[Any] = []
    _wire(monkeypatch, events, folds, over_cap=False)

    view = await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")

    assert "index start" not in events
    assert folds == [None]
    assert "opencti:a" in view.issues


async def test_an_unreadable_index_leaves_the_fold_to_read_it_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    folds: list[Any] = []
    _wire(monkeypatch, events, folds, index_fails=True)

    view = await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")

    assert folds == [None]
    assert "opencti:a" in view.issues


async def test_a_failed_product_read_cancels_the_index_read(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    folds: list[Any] = []
    _wire(monkeypatch, events, folds, products_fail=True)

    with pytest.raises(RuntimeError, match="product read failed"):
        await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")

    assert "index cancelled" in events
    assert "index end" not in events
    assert folds == []


async def test_inventory_names_uses_the_index_given_instead_of_reading_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read_index(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("the index given is used, never read again")

    asset = SimpleNamespace(id=uuid.uuid4(), name="web-01")
    given = SimpleNamespace(match=lambda value, **_kw: ("hostname", [asset] if value.startswith("web-") else []))
    monkeypatch.setattr(asset_store, "identifier_index", read_index)
    monkeypatch.setattr(asset_store, "MAX_LOOKUP_KEYS", 1)

    @asynccontextmanager
    async def nested() -> Any:
        yield None

    db = cast(Any, SimpleNamespace(begin_nested=nested))
    out = await ctem_case_assets.inventory_names(db, ORG, ["web-01", "db-01"], index=given)

    assert out == {"web-01": (str(asset.id), "web-01")}
