"""One finished OpenAEV simulation moves a case once, whatever OpenAEV repeats (#7536).

- OpenAEV notifies every later update of a finished simulation: the second delivery of
  one run writes no history entry and raises nothing.
- The simulation relaunched ends at another date: it moves the case again, with an
  event id of its own even when its message is the same.
- An end date that cannot be read keeps the former behaviour.
- A delivery cut or failed before its events were raised gives its claim back.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_routing, exposure_settle, openaev_deliveries
from app.services.ctem.cases import openaev_events as aev
from app.services.ctem.core import loop_stream

EVENT = "simulation_finished"
DELIVERY = {"_openaev_event": {"resource_type": "SIMULATION", "resource_id": "sim-1", "message": "ended"}}


def _case(ref: str = "sim-1") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        state="validating",
        remediation_kind="patch",
        trigger_path="surface_drift",
        severity="P2",
        sla_due_at=None,
        owner_user_id=None,
        risk_scenario_ids=[],
        demo=False,
        validations=[{"provider": "openaev", "ref": ref, "result": "pending"}],
    )


class _Db:
    def __init__(self, world: _World) -> None:
        self.world = world

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    def add(self, row: Any) -> None:
        self.world.history.append(row)

    async def commit(self) -> None:
        if self.world.commit_error is not None:
            raise self.world.commit_error


class _World:
    """The cases, OpenAEV's answer, Redis and the events raised."""

    def __init__(self) -> None:
        self.cases = [_case()]
        self.body: Any = {"exercise_end_date": "2026-01-02T03:04:05Z"}
        self.reads = 0
        self.keys: set[str] = set()
        self.history: list[Any] = []
        self.raised: list[tuple[str, str | None]] = []
        self.publishes = True
        self.commit_error: BaseException | None = None

    async def set(self, key: str, _value: str, *, nx: bool = False, ex: int | None = None) -> bool | None:
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True

    async def delete(self, key: str) -> None:
        self.keys.discard(key)

    async def deliver(self) -> int:
        return await openaev_deliveries.note_event(EVENT, DELIVERY, verified=True, integration_id="i1")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    from app.core import config

    state = _World()

    async def _client() -> _World:
        return state

    async def _read(_integration_id: str, _path: str, **_kw: Any) -> Any:
        state.reads += 1
        return state.body

    async def _matching(_db: Any, resource_id: str, scenario_id: str | None = None) -> list[Any]:
        return [c for c in state.cases if aev.references(c, [], resource_id, scenario_id)]  # type: ignore[arg-type]

    async def _publish(_name: str, data: dict[str, Any], *, event_id: str | None = None) -> str | None:
        if not state.publishes:
            return None
        state.raised.append((str(data.get("case_id")), event_id))
        return event_id

    async def _nothing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(config.settings, "platform_mode", "xtm_one")
    monkeypatch.setattr("app.core.redis.redis_client", _client)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Db(state))
    monkeypatch.setattr("app.services.platform_events.publish", _publish)
    monkeypatch.setattr(aev, "_read_object", _read)
    monkeypatch.setattr(aev, "matching_cases", _matching)
    monkeypatch.setattr(exposure_settle, "note_finished_scan", _nothing)
    monkeypatch.setattr(loop_stream, "publish_case_updates", _nothing)
    monkeypatch.setattr(case_routing, "stamp_owners", _nothing)
    return state


async def test_a_later_update_of_a_finished_simulation_moves_nothing(world: _World) -> None:
    assert await world.deliver() == 1
    assert await world.deliver() == 0
    assert [(r.kind, r.to_value) for r in world.history] == [(aev.HISTORY_KIND, EVENT)]
    assert len(world.raised) == 1
    assert world.reads == 2, "the scenario and the end date come from one read per delivery"


async def test_a_relaunched_simulation_moves_the_case_again_under_its_own_event_id(world: _World) -> None:
    await world.deliver()
    world.body = {"exercise_end_date": "2026-01-02T09:00:00Z"}
    assert await world.deliver() == 1
    assert len(world.history) == 2
    assert len({event_id for _case_id, event_id in world.raised}) == 2


async def test_each_case_of_the_simulation_moves_once(world: _World) -> None:
    world.cases = [_case(), _case("scenario:s-1")]
    world.body = {"exercise_end_date": "2026-01-02T03:04:05Z", "exercise_scenario": {"scenario_id": "s-1"}}
    assert await world.deliver() == 2
    assert await world.deliver() == 0
    assert {case_id for case_id, _event_id in world.raised} == {str(c.id) for c in world.cases}


@pytest.mark.parametrize("body", [None, {}, {"exercise_end_date": None}, {"exercise_end_date": " "}])
async def test_an_unread_end_date_delivers_as_before(world: _World, body: Any) -> None:
    world.body = body
    assert await world.deliver() == 1 and await world.deliver() == 1
    assert len(world.history) == 2 and world.keys == set()
    assert len({event_id for _case_id, event_id in world.raised}) == 1, "one event id: the run dedupe keeps one run"


async def test_a_repeat_whose_case_already_moved_is_not_raised_as_caseless(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _window(_simulation_id: str) -> dict[str, Any]:
        return {"simulation_id": "sim-1", "scenario_id": "s-1", "assets": []}

    monkeypatch.setattr(aev, "read_window", _window)
    assert await world.deliver() == 1 and await world.deliver() == 0
    assert [case_id for case_id, _event_id in world.raised] == [str(world.cases[0].id)]


@pytest.mark.parametrize("error", [RuntimeError("database gone"), asyncio.CancelledError()])
async def test_a_delivery_cut_before_its_commit_leaves_the_case_to_its_retry(
    world: _World, error: BaseException
) -> None:
    world.commit_error = error
    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await world.deliver()
    else:
        assert await world.deliver() == 0
    assert world.keys == set() and world.raised == []
    world.commit_error = None
    assert await world.deliver() == 1


async def test_an_event_that_was_not_raised_gives_its_claim_back(world: _World) -> None:
    world.publishes = False
    assert await world.deliver() == 0
    world.publishes = True
    assert await world.deliver() == 1
