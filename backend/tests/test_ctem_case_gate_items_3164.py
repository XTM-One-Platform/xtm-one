# SPDX-License-Identifier: Apache-2.0
"""The case read's gate items come from one work item read, not one per key (#3164)."""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import gate_keys
from app.services.ctem.decisions import case_gate_records_view as view

_CASE = str(uuid.UUID(int=3164))
_VIEWER = uuid.UUID(int=1)


def _item(key: str, ident: str, *, needs_human: bool = True) -> dict[str, Any]:
    return {"id": ident, "correlation_key": key, "needs_human": needs_human, "created_by_agent_id": None}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from app.services import work_item as work_item_service

    seen: list[dict[str, Any]] = []
    stored = [
        _item(f"ctem:review:{_CASE}", "r1"),
        *(_item(f"ctem:validation:{_CASE}", f"v{n}") for n in range(7)),
        _item(f"ctem:evidence:{_CASE}", "e1"),
        _item(f"ctem:review:{_CASE}x", "other-case"),
    ]

    async def _list(**kwargs: Any) -> list[dict[str, Any]]:
        seen.append(kwargs)
        wanted = set(kwargs["correlation_keys"])
        return [item for item in stored if item["correlation_key"] in wanted]

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    return seen


async def test_gate_items_read_once_and_keep_five_per_key(calls: list[dict[str, Any]]) -> None:
    found = await view._gate_items(_CASE, _VIEWER)
    assert len(calls) == 1
    # The exact keys of the catalog (an indexed IN), never a substring search on the case id.
    assert set(calls[0]["correlation_keys"]) == set(gate_keys.item_keys(_CASE))
    assert "search" not in calls[0] and "correlation_key_prefix" not in calls[0]
    assert calls[0]["user_id"] == str(_VIEWER) and calls[0]["open_only"] is False
    by_gate: dict[str, list[str]] = {}
    for item in found:
        by_gate.setdefault(item["_gate"], []).append(item["id"])
    assert by_gate == {
        "ctem.analyst_review": ["r1"],
        "ctem.validation.non_readonly": ["v0", "v1", "v2", "v3", "v4"],
    }
    assert set(gate_keys.item_keys(_CASE)) >= {f"ctem:review:{_CASE}", f"ctem:validation:{_CASE}"}


async def test_items_by_key_reads_nothing_without_keys(calls: list[dict[str, Any]]) -> None:
    assert await view._items_by_key(_CASE, set(), _VIEWER) == {}
    assert calls == []


async def test_items_by_key_open_only_for_other_decisions(calls: list[dict[str, Any]]) -> None:
    found = await view._items_by_key(_CASE, {f"ctem:evidence:{_CASE}"}, _VIEWER, open_only=True)
    assert calls[0]["open_only"] is True
    assert calls[0]["correlation_keys"] == [f"ctem:evidence:{_CASE}"]
    assert found == {f"ctem:evidence:{_CASE}": [_item(f"ctem:evidence:{_CASE}", "e1")]}


async def test_other_decisions_reuses_the_open_keys_it_is_given(
    calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.cases import open_gates

    async def _never(*_args: Any, **_kwargs: Any) -> set[str]:
        raise AssertionError("the open keys were read again")

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _never)

    class _Rows:
        def scalars(self) -> list[Any]:
            return []

        def all(self) -> list[Any]:
            return []

    class _Db:
        async def execute(self, *_args: Any, **_kwargs: Any) -> _Rows:
            return _Rows()

    # No decision row: the item is served without one; the point is that no second key read ran.
    db = cast(AsyncSession, _Db())
    await view.other_decisions(db, _CASE, viewer_id=_VIEWER, open_keys={f"ctem:evidence:{_CASE}"})
    assert calls[0]["correlation_keys"] == [f"ctem:evidence:{_CASE}"] and calls[0]["open_only"] is True


def test_the_keys_clause_is_an_exact_in_on_the_key() -> None:
    from datetime import UTC, datetime

    from app.services import work_item as wi_service

    def _clauses(keys: list[str] | None) -> list[Any]:
        clauses: list[Any] = wi_service._filter_clauses(
            owner_agent_id=None,
            status=None,
            correlation_key=None,
            open_only=False,
            stale_only=False,
            search=None,
            now=datetime.now(UTC),
            correlation_keys=keys,
        )
        return clauses

    (clause,) = _clauses(["ctem:b", "ctem:a", "ctem:a"])
    sql = str(clause)
    assert "work_items.correlation_key IN" in sql and "LIKE" not in sql
    assert _clauses(None) == []
    # An empty set matches nothing, never everything.
    (empty,) = _clauses([])
    assert "IN" in str(empty)
