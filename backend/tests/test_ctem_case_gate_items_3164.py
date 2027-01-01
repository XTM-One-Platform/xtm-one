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


def _item(key: str, ident: str, *, needs_human: bool = True, status: str = "blocked") -> dict[str, Any]:
    return {
        "id": ident,
        "correlation_key": key,
        "needs_human": needs_human,
        "status": status,
        "created_by_agent_id": None,
    }


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from app.services import work_item as work_item_service

    seen: list[dict[str, Any]] = []
    stored = [
        _item(f"ctem:review:{_CASE}", "r1", status="done"),
        *(_item(f"ctem:validation:{_CASE}", f"v{n}") for n in range(7)),
        _item(f"ctem:evidence:{_CASE}", "e0", status="done"),
        _item(f"ctem:evidence:{_CASE}", "e1"),
        _item(f"ctem:evidence:{_CASE}", "e2", needs_human=False),
        _item(f"ctem:review:{_CASE}x", "other-case"),
    ]

    async def _list(**kwargs: Any) -> list[dict[str, Any]]:
        seen.append(kwargs)
        wanted = set(kwargs["correlation_keys"])
        found = [item for item in stored if item["correlation_key"] in wanted]
        if kwargs.get("open_only"):
            found = [item for item in found if item["status"] != "done"]
        return found[: kwargs["limit"]]

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    return seen


#: No item of these tests has an id a decision row could name, so no decision is read.
_DB = cast(AsyncSession, None)


async def test_gate_items_read_once_and_keep_five_per_key(calls: list[dict[str, Any]]) -> None:
    cards = await view.read_cards(_DB, _CASE, viewer_id=_VIEWER, open_keys=set())
    assert len(calls) == 1
    # The exact keys of the catalog (an indexed IN), never a substring search on the case id.
    assert set(calls[0]["correlation_keys"]) == set(gate_keys.item_keys(_CASE))
    assert "search" not in calls[0] and "correlation_key_prefix" not in calls[0]
    # A finished gate item is still the record of its gate: no status filter.
    assert calls[0]["user_id"] == str(_VIEWER) and "open_only" not in calls[0]
    by_gate: dict[str, list[str]] = {}
    for item in cards.gates:
        by_gate.setdefault(item["_gate"], []).append(item["id"])
    assert by_gate == {
        "ctem.analyst_review": ["r1"],
        "ctem.validation.non_readonly": ["v0", "v1", "v2", "v3", "v4"],
    }
    assert cards.others == []


async def test_the_other_decisions_are_open_and_waiting_alone(calls: list[dict[str, Any]]) -> None:
    """A finished item, or one that asks nobody, is no open decision; the viewer's workspaces are read once (#6303)."""
    evidence = f"ctem:evidence:{_CASE}"
    readable = [uuid.UUID(int=7)]
    cards = await view.read_cards(
        _DB, _CASE, viewer_id=_VIEWER, open_keys={evidence, f"ctem:review:{_CASE}"}, readable=readable
    )
    assert len(calls) == 2
    assert set(calls[0]["correlation_keys"]) == set(gate_keys.item_keys(_CASE))
    assert calls[1]["correlation_keys"] == [evidence] and calls[1]["open_only"] is True
    assert all(call["readable_workspaces"] is readable for call in calls)
    assert [item["id"] for item in cards.others] == ["e1"]
    assert {item["id"] for item in cards.gates} == {"r1", "v0", "v1", "v2", "v3", "v4"}


async def test_finished_gate_cards_never_hide_an_open_decision_of_another_key(
    calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each list has its own limit: gate cards that fill theirs leave the open decision of another key in place."""
    monkeypatch.setattr(view, "CASE_ITEMS_MAX", 3)
    evidence = f"ctem:evidence:{_CASE}"
    cards = await view.read_cards(_DB, _CASE, viewer_id=_VIEWER, open_keys={evidence})
    assert len(cards.gates) == 3
    assert [item["id"] for item in cards.others] == ["e1"]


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
