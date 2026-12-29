"""#2811: the case reads the UI makes carry the catch-up place, or the spent asks of an orphan.

``with_catch_up`` adds ``catch_up`` (the backlog place of #2345) to an open case
still waiting for an ask, and ``catch_up_spent`` to one whose asks are spent with
no run and no open item: the cases list "Waits on" and the case page read them.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.cases import case_routing as routing
from tests.test_ctem_case_routing import LOOP, _case, _Db, _fleets, _loop


async def test_spent_asks_with_no_run_and_no_item_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    _fleets(monkeypatch, [_loop()])
    spent, once = _case("P2", 1), _case("P2", 2)
    asked = [(spent.id, LOOP)] * routing.MAX_ASKS + [(once.id, LOOP)]
    db = _Db([spent, once], asked=asked, open_keys=[])
    assert await routing.asks_spent(db, [spent.id, once.id]) == {str(spent.id)}  # type: ignore[arg-type]


async def test_spent_asks_with_an_open_item_are_not_an_orphan(monkeypatch: pytest.MonkeyPatch) -> None:
    _fleets(monkeypatch, [_loop()])
    case = _case("P1", 1)
    db = _Db([case], asked=[(case.id, LOOP)] * routing.MAX_ASKS, open_keys=[f"ctem:f1:case:{case.id}"])
    assert await routing.asks_spent(db, [case.id]) == set()  # type: ignore[arg-type]


async def test_spent_asks_answer_nothing_without_an_active_owner_or_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    _fleets(monkeypatch, [_loop(active=False)])
    case = _case("P1", 1)
    db = _Db([case], asked=[(case.id, LOOP)] * routing.MAX_ASKS, open_keys=[])
    assert await routing.asks_spent(db, [case.id]) == set()  # type: ignore[arg-type]
    assert await routing.asks_spent(db, []) == set()  # type: ignore[arg-type]


async def test_an_unreadable_spent_read_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(routing, "case_fleets", broken)
    assert await routing.asks_spent(object(), ["x"]) == set()  # type: ignore[arg-type]


async def test_rows_carry_the_place_or_the_spent_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    place = {
        "position": 260,
        "backlog": 294,
        "batch_size": 100,
        "passes_ahead": 2,
        "sweep_seconds": 3600,
        "asked_before": 0,
    }

    async def places(_db: Any, ids: Any, **_k: Any) -> dict[str, dict[str, Any]]:
        return {"a": place} if "a" in {str(i) for i in ids} else {}

    async def spent(_db: Any, ids: Any) -> set[str]:
        assert "a" not in {str(i) for i in ids}
        return {"b"} & {str(i) for i in ids}

    monkeypatch.setattr(routing, "catch_up_places", places)
    monkeypatch.setattr(routing, "asks_spent", spent)
    rows: list[dict[str, Any]] = [
        {"id": "a", "state": "new"},
        {"id": "b", "state": "new"},
        {"id": "c", "state": "new"},
        {"id": "d", "state": "resolved"},
    ]
    await routing.with_catch_up(object(), rows)  # type: ignore[arg-type]
    assert rows[0]["catch_up"] == place and "catch_up_spent" not in rows[0]
    assert rows[1]["catch_up_spent"] is True and "catch_up" not in rows[1]
    assert "catch_up" not in rows[2] and "catch_up_spent" not in rows[2]
    assert "catch_up" not in rows[3] and "catch_up_spent" not in rows[3]


async def test_closed_rows_read_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no read for closed cases")

    monkeypatch.setattr(routing, "catch_up_places", never)
    rows: list[dict[str, Any]] = [{"id": "d", "state": "resolved"}]
    await routing.with_catch_up(object(), rows)  # type: ignore[arg-type]
    assert rows == [{"id": "d", "state": "resolved"}]
