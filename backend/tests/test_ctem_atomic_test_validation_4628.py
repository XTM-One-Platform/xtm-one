"""A one-off validation runs as an atomic test and its result moves the case (#4628).

One inject with no recurrence, on a contract with atomic testing, runs as an OpenAEV atomic
test (no scenario left behind); the case records the inject id as its validation ref, and
``atomic_test_finished`` moves that case like ``simulation_finished``: one history entry, one
``ctem_case.validation_finished``, once per inject and run end.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services import openaev_trigger_provisioning as prov
from app.services.ctem.cases import openaev_events as aev
from app.services.ctem.sources import platform_sources as sources


def _delivery(event: str, resource_type: str, resource_id: str, message: str = "m") -> dict[str, Any]:
    return {
        "_openaev_event": {
            "event_type": event,
            "operation": "UPDATE",
            "resource_type": resource_type,
            "resource_id": resource_id,
            "message": message,
            "platform_url": "https://aev.example",
        }
    }


def _case(**kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "vertical": "cyber",
        "state": "in_progress",
        "remediation_kind": "patch",
        "trigger_path": "surface_drift",
        "severity": "P2",
        "sla_due_at": None,
        "owner_user_id": None,
        "risk_scenario_ids": [],
        "validations": [],
    }
    base.update(kw)
    return SimpleNamespace(**base)


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def test_the_loop_listens_to_atomic_test_finished_and_routes_it_to_cases() -> None:
    assert "atomic_test_finished" in aev.CASE_EVENT_KEYS
    assert "atomic_test_finished" in ba.CTEM_OPENAEV_LOOP_EVENTS
    assert "atomic_test_finished" in prov.EVENTS
    config = ba.CTEM_F2_OPENAEV_ASSIGNMENT["trigger_config"]
    assert "atomic_test_finished" in prov.read_provision_spec(config)["events"]
    # The platform listener source provisions it whatever path is on, as the other case events.
    assert "atomic_test_finished" in sources.openaev_events({})
    body = prov.trigger_body(
        {"fleet": "F", "purpose": "P", "events": ["atomic_test_finished"]}, "atomic_test_finished", "n1"
    )
    assert body["notification_trigger_resource_type"] == "INJECT"


async def test_an_atomic_test_result_moves_the_case_whose_ref_is_the_inject(monkeypatch: pytest.MonkeyPatch) -> None:
    waiting = _case(validations=[{"provider": "openaev", "ref": "inj-1", "result": "pending"}])
    other = _case(validations=[{"provider": "openaev", "ref": "sim-9", "result": "pending"}])

    async def _matching(_db: Any, resource_id: str, scenario_id: Any = None) -> list[Any]:
        assert scenario_id is None  # an atomic test has no scenario to read
        return [c for c in (waiting, other) if aev.references(c, [], resource_id, scenario_id)]

    async def _no_read(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no simulation read for an atomic test")

    monkeypatch.setattr(aev, "matching_cases", _matching)
    monkeypatch.setattr(aev, "simulation_scenario", _no_read)
    monkeypatch.setattr(aev, "read_window", _no_read)
    db = _Db()
    out = await aev.route(db, "atomic_test_finished", _delivery("atomic_test_finished", "INJECT", "inj-1"))
    assert len(out) == 1
    name, data, _eid = out[0]
    assert name == aev.CASE_VALIDATION_FINISHED
    assert data["case_id"] == str(waiting.id)
    assert data["openaev"] == {
        "event": "atomic_test_finished",
        "resource_type": "INJECT",
        "resource_id": "inj-1",
        "platform_url": "https://aev.example",
    }
    assert [(r.kind, r.to_value, r.evidence) for r in db.added] == [
        (aev.HISTORY_KIND, "atomic_test_finished", "openaev:inj-1")
    ]


async def test_an_unrelated_inject_moves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _matching(_db: Any, _resource_id: str, _scenario_id: Any = None) -> list[Any]:
        return []

    monkeypatch.setattr(aev, "matching_cases", _matching)
    db = _Db()
    assert await aev.route(db, "atomic_test_finished", _delivery("atomic_test_finished", "INJECT", "x")) == []
    assert db.added == []


class _Redis:
    def __init__(self) -> None:
        self.keys: set[str] = set()

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool | None:
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True

    async def delete(self, key: str) -> int:
        self.keys.discard(key)
        return 1


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"end": "2026-12-10T11:00:00Z", "reads": [], "redis": _Redis()}

    async def read(integration_id: str, path: str) -> Any:
        state["reads"].append(path)
        status = {"status_name": "SUCCESS", "tracking_end_date": state["end"]} if state["end"] else None
        return {"inject_id": path.rsplit("/", 1)[-1], "inject_status": status}

    async def client() -> Any:
        return state["redis"]

    monkeypatch.setattr(aev, "_read_object", read)
    monkeypatch.setattr("app.core.redis.redis_client", client)
    return state


async def _repeat() -> bool:
    repeat, _claim = await aev.claim_occurrence(
        "atomic_test_finished",
        _delivery("atomic_test_finished", "INJECT", "inj-1"),
        integration_id="i1",
        assignment_id="a1",
        verified=True,
    )
    return repeat


async def test_a_later_update_of_a_finished_atomic_test_is_a_repeat(world: dict[str, Any]) -> None:
    assert await _repeat() is False
    assert await _repeat() is True
    assert world["reads"] == ["/api/atomic-testings/inj-1", "/api/atomic-testings/inj-1"]
    # A new run end (a later execution) is delivered again.
    world["end"] = "2026-12-11T09:00:00Z"
    assert await _repeat() is False


async def test_an_atomic_test_without_an_end_date_fails_open(world: dict[str, Any]) -> None:
    world["end"] = None
    assert await _repeat() is False
    assert await _repeat() is False


def test_the_one_off_rule_is_in_every_validation_launch_step() -> None:
    rule = ba.CTEM_ONE_OFF_ATOMIC_RULE
    assert "manage_openaev_atomic_testing" in rule and "record_ctem_case_validation" in rule
    assert "inject id" in rule
    # Several injects, a recurrence or no atomic testing keep the scenario path.
    assert "keep the scenario path" in rule
    # The f1 and f2 re-test steps and the case loop's gate answered step all carry it.
    carrying = [a for a in ba.BUILTIN_ASSIGNMENTS if rule in str(a.get("prompt") or "")]
    assert len(carrying) >= 3
    gate = ba._gate_answered_assignment(ba._CTEM_F2_COMMON, fleet_key=ba.CTEM_F2_CASE_KEY)
    assert rule in gate["prompt"]
    # The scenario launch stays the default of a validation of several injects.
    assert "manage_openaev_scenario launch" in gate["prompt"]
