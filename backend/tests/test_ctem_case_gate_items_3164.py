# SPDX-License-Identifier: Apache-2.0
"""The case read's gate items come from one work item read, not one per key (#3164)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import ctem_case_gate_records as gates
from app.services import ctem_case_gate_records_view as view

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
        return list(stored)

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    return seen


async def test_gate_items_read_once_and_keep_five_per_key(calls: list[dict[str, Any]]) -> None:
    found = await view._gate_items(_CASE, _VIEWER)
    assert len(calls) == 1
    assert calls[0]["correlation_key_prefix"] == "ctem:" and calls[0]["search"] == _CASE
    assert calls[0]["user_id"] == str(_VIEWER) and calls[0]["open_only"] is False
    by_gate: dict[str, list[str]] = {}
    for item in found:
        by_gate.setdefault(item["_gate"], []).append(item["id"])
    assert by_gate == {
        "ctem.analyst_review": ["r1"],
        "ctem.validation.non_readonly": ["v0", "v1", "v2", "v3", "v4"],
    }
    assert set(gates.item_keys(_CASE)) >= {f"ctem:review:{_CASE}", f"ctem:validation:{_CASE}"}


async def test_items_by_key_reads_nothing_without_keys(calls: list[dict[str, Any]]) -> None:
    assert await view._items_by_key(_CASE, set(), _VIEWER) == {}
    assert calls == []


async def test_items_by_key_open_only_for_other_decisions(calls: list[dict[str, Any]]) -> None:
    found = await view._items_by_key(_CASE, {f"ctem:evidence:{_CASE}"}, _VIEWER, open_only=True)
    assert calls[0]["open_only"] is True
    assert found == {f"ctem:evidence:{_CASE}": [_item(f"ctem:evidence:{_CASE}", "e1")]}
