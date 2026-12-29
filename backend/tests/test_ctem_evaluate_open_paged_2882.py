# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#2882: ``evaluate_open`` decides one page of the gated signals under a deadline and answers a cursor."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

ORG = uuid.uuid4()
ADMIN = uuid.uuid4()
#: The stubbed cost of deciding one signal, on the fake clock.
ROW_SECONDS = 0.3


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _backlog(count: int, state: str = "watchlist") -> list[Any]:
    rows = [SimpleNamespace(id=uuid.uuid4(), state=state, recorded_by="system") for _ in range(count)]
    return sorted(rows, key=lambda r: r.id)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(rows=[], decided=[], clock=_Clock(), reads=[])

    async def _page(_db: Any, *, organization_id: Any, states: tuple[str, ...], after: Any, size: int) -> Any:
        assert organization_id == ORG
        selection = [r for r in state.rows if r.state in states]
        state.reads.append(states)
        rest = [r for r in selection if after is None or r.id > after]
        return len(selection), rest[:size]

    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        state.clock.now += ROW_SECONDS
        state.decided.append(row.id)

    async def _profile(_db: Any, _org: Any) -> Any:
        return None

    async def _links(_db: Any, _org: Any) -> list[Any]:
        return []

    async def _cve(*_a: Any, **_k: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> Any:
        return gate.ScenarioIndex(note="")

    monkeypatch.setattr(store, "_gated_page", _page)
    monkeypatch.setattr(store, "evaluate", _evaluate)
    monkeypatch.setattr(store, "_profile", _profile)
    monkeypatch.setattr(store, "_primary_assets", _links)
    monkeypatch.setattr(store, "prepare_cve_reads", _cve)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    return state


async def _call(world: SimpleNamespace, **kwargs: Any) -> dict[str, Any]:
    return await store.evaluate_open(None, organization_id=ORG, user_id=ADMIN, clock=world.clock, **kwargs)  # type: ignore[arg-type]


async def test_a_large_backlog_answers_before_the_deadline_with_a_cursor(world: SimpleNamespace) -> None:
    world.rows = _backlog(1200)
    answer = await _call(world, limit=store.MAX_BULK)
    # 60 s at 0.3 s a row: the deadline stops the page well before the 1,200 rows are decided.
    assert world.clock.now <= store.TRIAGE_DEADLINE_SECONDS + ROW_SECONDS
    assert answer["evaluated"] == len(world.decided) < 1200
    assert answer["deferred"] == 1200 - answer["evaluated"] > 0
    assert answer["total"] == 1200
    assert answer["truncated"] is True
    assert answer["next_cursor"] == str(world.decided[-1])
    assert answer["counts"] == {"watchlist": answer["evaluated"]}


async def test_looping_on_next_cursor_evaluates_every_signal_once(world: SimpleNamespace) -> None:
    world.rows = _backlog(1200)
    cursor: str | None = None
    pages = 0
    while True:
        answer = await _call(world, limit=store.MAX_BULK, cursor=cursor)
        pages += 1
        cursor = answer["next_cursor"]
        if cursor is None:
            assert answer["truncated"] is False
            break
        assert pages < 50
    assert pages > 1
    assert len(world.decided) == len(set(world.decided)) == 1200
    assert set(world.decided) == {r.id for r in world.rows}


async def test_the_limit_cuts_a_page_and_the_cursor_continues_it(world: SimpleNamespace) -> None:
    world.rows = _backlog(5)
    first = await _call(world, limit=2, seconds=1000)
    assert (first["evaluated"], first["deferred"], first["total"], first["truncated"]) == (2, 0, 5, True)
    rest = await _call(world, limit=10, cursor=first["next_cursor"], seconds=1000)
    assert (rest["evaluated"], rest["next_cursor"], rest["truncated"]) == (3, None, False)
    assert world.decided == [r.id for r in world.rows]


async def test_a_state_filter_evaluates_that_state_alone(world: SimpleNamespace) -> None:
    world.rows = sorted(_backlog(3, "watchlist") + _backlog(4, "new") + _backlog(2, "discarded"), key=lambda r: r.id)
    answer = await _call(world, state="watchlist", seconds=1000)
    assert answer["total"] == 3 and answer["evaluated"] == 3
    assert world.reads == [("watchlist",)]
    assert {r.id for r in world.rows if r.state == "watchlist"} == set(world.decided)


async def test_a_selection_over_the_cap_is_never_cut_silently(world: SimpleNamespace) -> None:
    world.rows = _backlog(store.MAX_BULK + 500, "new")
    first = await _call(world, limit=store.MAX_BULK + 1000, seconds=10_000)
    # The limit is capped at MAX_BULK, and the answer says so: total, a cursor and truncated.
    assert first["evaluated"] == store.MAX_BULK
    assert first["total"] == store.MAX_BULK + 500
    assert first["truncated"] is True and first["next_cursor"]
    second = await _call(world, limit=store.MAX_BULK, cursor=first["next_cursor"], seconds=10_000)
    assert second["evaluated"] == 500 and second["next_cursor"] is None
    assert len(set(world.decided)) == store.MAX_BULK + 500


async def test_the_default_page_and_an_empty_selection(world: SimpleNamespace) -> None:
    world.rows = _backlog(store.TRIAGE_PAGE + 1, "confirmed")
    answer = await _call(world, seconds=10_000)
    assert answer["evaluated"] == store.TRIAGE_PAGE and answer["truncated"] is True
    world.rows = []
    empty = await _call(world)
    assert empty == {
        "evaluated": 0,
        "counts": {},
        "deferred": 0,
        "undecided": 0,
        "undecided_ids": [],
        "total": 0,
        "next_cursor": None,
        "truncated": False,
    }


async def test_a_bad_state_or_cursor_is_refused(world: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="state must be one of"):
        await _call(world, state="case_opened")
    with pytest.raises(ValueError, match="cursor must be"):
        await _call(world, cursor="not-a-uuid")
    assert world.decided == []
