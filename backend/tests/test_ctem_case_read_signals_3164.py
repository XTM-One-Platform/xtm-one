"""#3164: a one-case read reads only that case's signal members, never every case-bound signal."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.reporting import cases_view as view_of


class _Db:
    def __init__(self, user: Any, ids: list[uuid.UUID]) -> None:
        self.user = user
        self.ids = ids
        self.queries: list[str] = []

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.user

    async def execute(self, query: Any) -> Any:
        self.queries.append(str(query))
        return SimpleNamespace(scalars=lambda: list(self.ids))


async def test_signal_members_with_only_reads_those_ids() -> None:
    member = uuid.uuid4()
    db = _Db(SimpleNamespace(role="admin", is_admin=True), [member])
    assert await view_of.signal_members(db, str(uuid.uuid4()), only=[member]) == {f"signal:{member}"}
    assert "ctem_signals.id IN" in db.queries[-1]


async def test_signal_members_with_no_signal_member_reads_nothing() -> None:
    db = _Db(SimpleNamespace(role="admin", is_admin=True), [uuid.uuid4()])
    assert await view_of.signal_members(db, str(uuid.uuid4()), only=[]) == set()
    assert db.queries == []


async def test_signal_members_without_only_still_reads_every_case_bound_signal() -> None:
    db = _Db(SimpleNamespace(role="admin", is_admin=True), [uuid.uuid4()])
    await view_of.signal_members(db, str(uuid.uuid4()))
    assert "ctem_signals.id IN" not in db.queries[-1]


async def test_source_signal_members_with_no_signal_member_reads_nothing() -> None:
    db = _Db(None, [uuid.uuid4()])
    assert await view_of.source_signal_members(db, {"opencti:a"}, only=[]) == set()
    assert db.queries == []


def test_signal_ids_keeps_the_signal_members_only() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    members = [f"signal:{b}", "opencti:x", f"signal:{a}", "signal:not-a-uuid", f"signal:{a}"]
    assert view_of._signal_ids(members) == sorted([a, b])


async def test_a_case_read_passes_its_signal_ids_and_a_list_read_none(monkeypatch: pytest.MonkeyPatch) -> None:
    signal = uuid.uuid4()
    calls: list[Any] = []

    async def product_view(*_a: Any, **_kw: Any) -> view_of.ViewerView:
        return view_of.ViewerView()

    async def signal_members(_db: Any, _user_id: str, *, only: list[uuid.UUID] | None = None) -> set[str]:
        calls.append(("members", only))
        return set()

    async def source_signal_members(_db: Any, _seen: set[str], *, only: list[uuid.UUID] | None = None) -> set[str]:
        calls.append(("source", only))
        return set()

    async def signal_details(_db: Any, _signals: set[str]) -> dict[str, Any]:
        return {}

    async def with_facts(_db: Any, _user_id: str, view: view_of.ViewerView, _members: list[str]) -> Any:
        return view

    monkeypatch.setattr(view_of, "_product_view", product_view)
    monkeypatch.setattr(view_of, "_with_signal_facts", with_facts)
    monkeypatch.setattr(view_of, "signal_members", signal_members)
    monkeypatch.setattr(view_of, "source_signal_members", source_signal_members)
    monkeypatch.setattr(view_of, "signal_details", signal_details)

    await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a", f"signal:{signal}"])
    assert calls == [("members", [signal]), ("source", [signal])]
    calls.clear()
    await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    assert calls == [("members", None), ("source", None)]
