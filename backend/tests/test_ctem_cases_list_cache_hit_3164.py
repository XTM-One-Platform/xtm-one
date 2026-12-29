"""#3164: the cases list's cache-hit path and the posture's Server-Timing.

- The catch-up backlog order is read once per :data:`BACKLOG_READ_TTL_SECONDS`
  per worker for the case reads, never with an explicit ``now``.
- A list read whose viewer holds every case-bound signal skips the source match.
- The posture route names its phases in ``Server-Timing``.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Response

from app.api.v1 import ctem_metrics
from app.services.ctem.cases import case_routing as routing
from app.services.ctem.reporting import cases_view as view_of


def _backlog(monkeypatch: pytest.MonkeyPatch, cases: list[str]) -> list[int]:
    calls: list[int] = []

    async def plan(_db: Any, **_kw: Any) -> list[tuple[Any, str, int]]:
        calls.append(1)
        return [(SimpleNamespace(id=cid), "loop", 0) for cid in cases]

    monkeypatch.setattr(routing, "plan_catch_up_asks", plan)
    return calls


async def test_the_backlog_order_is_read_once_per_window(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _backlog(monkeypatch, ["a", "b"])
    first = await routing.catch_up_places(object(), ["b"])  # type: ignore[arg-type]
    second = await routing.catch_up_places(object(), ["a"])  # type: ignore[arg-type]
    assert first["b"]["position"] == 2 and second["a"]["position"] == 1
    assert calls == [1]


async def test_the_backlog_order_is_read_again_past_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _backlog(monkeypatch, ["a"])
    monkeypatch.setattr(routing, "BACKLOG_READ_TTL_SECONDS", 0.0)
    monkeypatch.setattr(routing, "BACKLOG_STALE_SECONDS", 0.0)
    await routing.catch_up_places(object(), ["a"])  # type: ignore[arg-type]
    await routing.catch_up_places(object(), ["a"])  # type: ignore[arg-type]
    assert calls == [1, 1]


async def test_a_read_with_its_own_now_is_never_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    calls = _backlog(monkeypatch, ["a"])
    now = datetime.now(UTC)
    await routing.catch_up_places(object(), ["a"], now=now)  # type: ignore[arg-type]
    await routing.catch_up_places(object(), ["a"], now=now)  # type: ignore[arg-type]
    assert calls == [1, 1]
    assert routing._backlog_memo == {}


async def test_an_unreadable_backlog_is_not_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(routing, "plan_catch_up_asks", broken)
    assert await routing.catch_up_places(object(), ["a"]) == {}  # type: ignore[arg-type]
    assert routing._backlog_memo == {}


def _signals(monkeypatch: pytest.MonkeyPatch, members: set[str]) -> list[str]:
    calls: list[str] = []

    async def product_view(*_a: Any, **_kw: Any) -> view_of.ViewerView:
        return view_of.ViewerView(issues={}, unavailable={"opencti:x"})

    async def signal_members(_db: Any, _user_id: str, *, only: Any = None) -> set[str]:
        calls.append("members")
        return set(members)

    async def source_signal_members(_db: Any, _seen: set[str], *, only: Any = None) -> set[str]:
        calls.append("source")
        return {"signal:from-source"}

    async def signal_details(_db: Any, _signals: set[str]) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(view_of, "_product_view", product_view)
    monkeypatch.setattr(view_of, "signal_members", signal_members)
    monkeypatch.setattr(view_of, "source_signal_members", source_signal_members)
    monkeypatch.setattr(view_of, "signal_details", signal_details)
    return calls


async def test_a_list_read_with_every_signal_skips_the_source_match(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _signals(monkeypatch, {f"signal:{uuid.uuid4()}"})
    view = await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    assert calls == ["members"]
    assert "signal:from-source" not in view.signals


async def test_a_list_read_without_the_right_reads_the_source_match(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _signals(monkeypatch, set())
    view = await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    assert calls == ["members", "source"]
    assert view.signals == {"signal:from-source"}


async def test_the_posture_names_its_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctem_metrics, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(ctem_metrics, "_resolve_vertical", lambda _u, _v: "cyber")

    async def redis() -> None:
        return None

    async def build(*_a: Any, **_k: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return {"stages": {}}, {}

    async def context(_db: Any, payload: dict[str, Any]) -> dict[str, Any]:
        return payload

    monkeypatch.setattr(ctem_metrics, "_redis_or_none", redis)
    monkeypatch.setattr(ctem_metrics, "_build_and_cache", build)
    monkeypatch.setattr(ctem_metrics, "_with_context", context)
    response = Response()
    body = await ctem_metrics.ctem_posture(response, vertical=None, db=None, user=SimpleNamespace(id=uuid.uuid4()))  # type: ignore[arg-type]
    assert body["refreshing"] is False
    header = response.headers["Server-Timing"]
    assert "cache-miss;dur=0.0" in header
    assert "build;dur=" in header and "context;dur=" in header
