# SPDX-License-Identifier: Apache-2.0
"""An inject enabled for one gate-approved case launch never stays enabled on the case scenario (#5482).

* ``manage_openaev_inject`` ``activation`` enabled=true on an inject of a case scenario: refused, nothing written.
* Disabling one, or enabling one of a scenario no case validates: written as before.
* An inject the gate was filed with disabled, enabled out of band before the launch: the launch leaves it
  disabled on the case scenario and names it; when approved it still runs for that launch.
* Every activation is read back after the launch and any drift from the state before the gate is restored.
* The validation gate records its scenario's activations at filing; the Gate answered wording forbids
  ``activation`` to prepare a launch and asks for the read-back.

HTTP and the database are mocked.
"""

from __future__ import annotations

import copy
import uuid
from typing import Any

import pytest
from app.agents import builtin_agents
from app.integrations.providers.openaev import build_tools
from app.integrations.providers.openaev import injects as injects_module
from app.integrations.providers.openaev import simulations
from app.services import ctem_copy_simulation, ctem_validation_scenario
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
#: The session is never used: the case events and the OpenAEV read are mocked.
_NO_DB: Any = None


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


def _inject(inject_id: str, *, enabled: bool) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Inject {inject_id}",
        "inject_injector_contract": {
            "injector_contract_id": f"contract-{inject_id}",
            "injector_contract_platforms": ["Windows"],
        },
        "inject_content": {},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [{"asset_group_id": "fleet"}],
        "inject_tags": [],
        "inject_enabled": enabled,
        "inject_expectations": [{"expectation_type": "PREVENTION"}],
    }


class _OpenAEV:
    """Case scenario ``s1``: ``a`` (retired, disabled), ``b`` (its successor, enabled), ``c`` (enabled)."""

    def __init__(self) -> None:
        self.injects = {
            "a": _inject("a", enabled=False),
            "b": _inject("b", enabled=True),
            "c": _inject("c", enabled=True),
        }
        self.launched: list[str] = []
        self.activations: list[tuple[str, bool]] = []
        self.enabled_at_launch: set[str] = set()
        self.drift_after_launch: dict[str, bool] = {}

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            self.launched.append(parts[2])
            self.enabled_at_launch = {i for i, row in self.injects.items() if row["inject_enabled"]}
            for iid, on in self.drift_after_launch.items():
                self.injects[iid]["inject_enabled"] = on
            return _Resp({"simulation_id": f"sim-of-{parts[2]}"}), None
        if method == "post":
            return _Resp({}), None
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "Windows"}), None
        if method == "get" and len(parts) == 4:
            return _Resp(list(copy.deepcopy(self.injects).values())), None
        if method == "get" and len(parts) == 5:
            return _Resp(copy.deepcopy(self.injects[parts[4]])), None
        if method == "put" and path.endswith("/activation"):
            self.activations.append((parts[4], kw["json"]["inject_enabled"]))
            self.injects[parts[4]]["inject_enabled"] = kw["json"]["inject_enabled"]
            return _Resp({}), None
        if method == "put" and len(parts) == 5:
            body = kw["json"]
            stored = self.injects[parts[4]]
            stored["inject_assets"] = list(body["inject_assets"])
            stored["inject_asset_groups"] = list(body["inject_asset_groups"])
            stored["inject_enabled"] = body.get("inject_enabled", True) is not False
            return _Resp(stored), None
        return _Resp({}), None


async def _call(name: str, arguments: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))
    assert not result.is_error, result.content
    return result.content


def _gate(monkeypatch: pytest.MonkeyPatch, approved: list[str] | None, filed: dict[str, bool] | None) -> None:
    async def approved_injects(case_id: str) -> list[str] | None:
        return list(approved) if approved is not None and case_id == "case-1" else None

    async def filed_activations(case_id: str) -> dict[str, bool] | None:
        return dict(filed) if filed is not None and case_id == "case-1" else None

    monkeypatch.setattr(ctem_copy_simulation, "approved_injects", approved_injects)
    monkeypatch.setattr(ctem_copy_simulation, "filed_activations", filed_activations)


def _case_scenario(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    async def launching_cases(scenario_id: str) -> list[str]:
        return ["case-1"] if scenario_id == scenario else []

    monkeypatch.setattr(ctem_copy_simulation, "launching_cases", launching_cases)


async def test_enabling_an_inject_of_a_case_scenario_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(injects_module, "_api", fake.api)
    _case_scenario(monkeypatch, "s1")
    answer = await _call(
        "manage_openaev_inject",
        {"action": "activation", "scope": "scenario", "parent_id": "s1", "inject_id": "a", "enabled": True},
    )
    assert answer.startswith("Refused: scenario s1 is the validation scenario of CTEM case(s) case-1")
    assert "for that launch only" in answer and "Inject a was not changed" in answer
    assert fake.activations == [] and fake.injects["a"]["inject_enabled"] is False


async def test_disabling_or_a_scenario_no_case_validates_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(injects_module, "_api", fake.api)
    _case_scenario(monkeypatch, "s1")
    off = await _call(
        "manage_openaev_inject",
        {"action": "activation", "scope": "scenario", "parent_id": "s1", "inject_id": "b", "enabled": False},
    )
    on = await _call(
        "manage_openaev_inject",
        {"action": "activation", "scope": "scenario", "parent_id": "s2", "inject_id": "a", "enabled": True},
    )
    assert off == "Inject b enabled=False." and on == "Inject a enabled=True."
    assert fake.activations == [("b", False), ("a", True)]


async def test_enabling_a_superseded_inject_is_refused_on_any_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    fake.injects["a"]["inject_description"] = "Old step.\nReplaced by b on 2026-12-14."
    monkeypatch.setattr(injects_module, "_api", fake.api)
    _case_scenario(monkeypatch, "s1")
    answer = await _call(
        "manage_openaev_inject",
        {"action": "activation", "scope": "scenario", "parent_id": "s2", "inject_id": "a", "enabled": True},
    )
    assert answer.startswith("Refused: inject a was replaced by b on 2026-12-14 (superseded)")
    assert "Inject a was not changed" in answer
    assert fake.activations == [] and fake.injects["a"]["inject_enabled"] is False


async def test_an_inject_enabled_out_of_band_is_restored_to_disabled_and_named(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    fake.injects["a"]["inject_enabled"] = True  # the gate run enabled it itself before the launch
    monkeypatch.setattr(simulations, "_api", fake.api)
    _gate(monkeypatch, ["a"], {"a": False, "b": True, "c": True})
    answer = await _call(
        "manage_openaev_scenario",
        {"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"], "inject_ids": ["a"]},
    )
    assert fake.launched == ["s1"]
    assert fake.enabled_at_launch == {"a"}  # the approved one runs for this launch, nothing else
    assert fake.injects["a"]["inject_enabled"] is False  # never left enabled on the case scenario
    assert fake.injects["b"]["inject_enabled"] is True and fake.injects["c"]["inject_enabled"] is True
    assert "Enabled out of band since the validation gate was filed: a" in answer


async def test_an_out_of_band_inject_not_approved_is_disabled_for_the_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    fake.injects["a"]["inject_enabled"] = True
    monkeypatch.setattr(simulations, "_api", fake.api)
    _gate(monkeypatch, ["b"], {"a": False, "b": True, "c": True})
    answer = await _call(
        "manage_openaev_scenario",
        {"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"]},
    )
    assert fake.enabled_at_launch == {"b"}
    assert fake.injects["a"]["inject_enabled"] is False and fake.injects["c"]["inject_enabled"] is True
    assert (
        "a (Inject a): disabled, it was disabled when the validation gate was filed and enabled since out of band"
        in answer
    )


async def test_the_launch_reads_back_and_restores_every_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    fake.drift_after_launch = {"a": True}  # enabled by something else while the launch ran
    monkeypatch.setattr(simulations, "_api", fake.api)
    _gate(monkeypatch, ["b"], None)
    answer = await _call(
        "manage_openaev_scenario",
        {"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"]},
    )
    assert fake.injects["a"]["inject_enabled"] is False
    assert "Activations restored after the launch: a disabled" in answer


async def test_a_clean_launch_says_the_activations_match(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _gate(monkeypatch, ["a"], None)
    answer = await _call(
        "manage_openaev_scenario",
        {"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"], "inject_ids": ["a"]},
    )
    assert fake.enabled_at_launch == {"a"}
    assert {i: r["inject_enabled"] for i, r in fake.injects.items()} == {"a": False, "b": True, "c": True}
    assert "Activations read back after the launch: all 3 inject(s) match their state before the gate" in answer


def test_filed_activations_of_reads_the_gate_payload() -> None:
    read = ctem_validation_scenario.filed_activations_of
    assert read({"filed_inject_activations": {"a": False, " b ": True, "c": "yes", "": True}}) == {
        "a": False,
        "b": True,
    }
    assert read({"filed_inject_activations": {}}) is None
    assert read({"filed_inject_activations": ["a"]}) is None and read(None) is None
    rows = [{"inject_id": "a", "inject_enabled": False}, {"inject_id": "b"}, {"x": 1}]
    assert ctem_validation_scenario.activations_of(rows) == {"a": False, "b": True}
    assert ctem_validation_scenario.activations_of({"content": rows}) == {"a": False, "b": True}


async def test_a_validation_gate_records_its_scenario_activations(monkeypatch: pytest.MonkeyPatch) -> None:
    case_id = uuid.uuid4()

    class _Event:
        kind = ctem_validation_scenario.SCENARIO_KIND

    async def events_of(db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {case_id: [_Event()]}

    async def creds(db: Any, user_id: str, provider: str, *, release: bool = True) -> Any:
        return "https://demo.openaev.io", {}

    async def api(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        assert path == "/api/scenarios/s1/injects"
        return _Resp([{"inject_id": "a", "inject_enabled": False}, {"inject_id": "b", "inject_enabled": True}]), None

    from app.integrations.providers.openaev import _common
    from app.services import ctem_cases_store, ctem_metrics_collector

    monkeypatch.setattr(ctem_cases_store, "events_of", events_of)
    monkeypatch.setattr(ctem_validation_scenario, "scenario_of", lambda events: {"scenario_id": "s1"})
    monkeypatch.setattr(ctem_metrics_collector, "_user_creds", creds)
    monkeypatch.setattr(_common, "_api", api)
    filed = await ctem_validation_scenario.with_filed_activations(_NO_DB, f"ctem:validation:{case_id}", {"x": 1}, "u1")
    assert filed == {"x": 1, "filed_inject_activations": {"a": False, "b": True}}
    # Another key, an atomic gate or no user: as given.
    assert await ctem_validation_scenario.with_filed_activations(_NO_DB, f"ctem:review:{case_id}", {}, "u1") == {}
    atomic = {"validation_scope": "atomic"}
    assert (
        await ctem_validation_scenario.with_filed_activations(_NO_DB, f"ctem:validation:{case_id}", atomic, "u1")
        == atomic
    )
    assert await ctem_validation_scenario.with_filed_activations(_NO_DB, f"ctem:validation:{case_id}", {}, None) == {}


def test_gate_answered_wording_forbids_activation_and_asks_the_read_back() -> None:
    from pathlib import Path

    source = Path(builtin_agents.__file__).read_text(encoding="utf-8")
    assert "Never call manage_openaev_inject activation to prepare a launch" in source
    assert "list the scenario's injects and write in the case note that every activation" in source
    assert "matches its state before the gate" in source
