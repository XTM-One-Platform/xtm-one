"""The signal members of a view build are read beside the product reads (#4152).

On ctem.one (1,934 members) a view build read the products, then the signal members
and their OpenCTI CVE lookup (0.6 to 2.9 s), which need no product answer. The signals
now go in a session of their own while the products answer; the view keeps them as
before, and a failed product read cancels them.

No DB / network: the product read, the signal read and the session are fakes.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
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


def _wire(
    monkeypatch: pytest.MonkeyPatch, events: list[str], *, products_fail: bool = False, signals_fail: bool = False
) -> None:
    signals_started = asyncio.Event()

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def member_ids(_db: Any, **_kw: Any) -> list[str]:
        return ["opencti:a", "signal:s1"]

    async def read_open_issues(_db: Any, _user: str, _vertical: str, **_kw: Any) -> source.SourceRead:
        events.append("products start")
        # The signal read starts while the products answer, never after them.
        await asyncio.wait_for(signals_started.wait(), timeout=2)
        events.append("products end")
        if products_fail:
            raise RuntimeError("product read failed")
        out = source.SourceRead()
        out.issues.append(SourceIssue(source="opencti", external_id="a", name="CVE-2026-1"))
        return out

    async def signal_members(db: Any, *, organization_id: Any, user_id: str, ids: Any = None) -> list[Any]:
        assert db is OWN_DB, "the signals are read in a session of their own"
        assert organization_id == ORG and user_id == "user-1" and ids is None
        events.append("signals start")
        signals_started.set()
        try:
            await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            events.append("signals cancelled")
            raise
        if signals_fail:
            raise RuntimeError("signal read failed")
        events.append("signals end")
        return [SourceIssue(source="signal", external_id="s1", name="CVE-2026-2")]

    @asynccontextmanager
    async def open_session() -> Any:
        yield OWN_DB

    async def no_reach(*_a: Any, **_kw: Any) -> tuple[Any, dict[str, str]]:
        return SimpleNamespace(reachers=[]), {}

    async def no(*_a: Any, **_kw: Any) -> bool:
        return False

    async def no_fold(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr("app.services.organizations.get_primary", get_primary)
    monkeypatch.setattr(source.store, "member_ids", member_ids)
    monkeypatch.setattr(source, "read_open_issues", read_open_issues)
    monkeypatch.setattr(source, "_signal_members", signal_members)
    monkeypatch.setattr(source, "_primary_asset_reach", no_reach)
    monkeypatch.setattr(own_session, "open_session", open_session)
    monkeypatch.setattr(source, "_reads_opencrq", no)
    monkeypatch.setattr(source, "_reads_opencti", no)
    monkeypatch.setattr(source, "_reads_openaev", no)
    monkeypatch.setattr(source, "fold_asset_identities", no_fold)


async def test_the_signals_are_read_while_the_products_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    _wire(monkeypatch, events)

    view = await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")

    assert events.index("signals start") < events.index("products end")
    assert events.count("signals start") == 1
    assert {"opencti:a", "signal:s1"} <= set(view.issues)
    assert {"opencti:a", "signal:s1"} <= view.open_ids


async def test_a_failed_product_read_cancels_the_signal_read(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    _wire(monkeypatch, events, products_fail=True)

    with pytest.raises(RuntimeError, match="product read failed"):
        await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")

    assert "signals cancelled" in events
    assert "signals end" not in events


async def test_a_failed_signal_read_fails_the_view_build_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    _wire(monkeypatch, events, signals_fail=True)

    with pytest.raises(RuntimeError, match="signal read failed"):
        await ctem_cases_view.read_view(NO_DB, "user-1", "cyber")
