# SPDX-License-Identifier: Apache-2.0
"""A sample-scope validation of a CTEM case runs the case scenario in place, never a copy (#4934).

* A sample launch with ``case_id`` creates no scenario, launches the case scenario and targets
  only the sampled assets; the answer names the targets the case note records.
* A sample retest of the same case creates no scenario.
* A sample launch outside any case still copies and never writes the original.
* Guard: a sample launch without ``case_id`` on a case's own scenario runs in place as that
  case's launch; on the scenario of several cases it is refused before any write.
* The boot repair links a sample copy a case validation ran, once.
* The case page names the copy the newest linked validation ran next to the case scenario.

HTTP and the database are mocked.
"""

from __future__ import annotations

import copy
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.services.ctem.repairs import openaev_copy_repair as ctem_openaev_copy_repair
from app.services.ctem.validation import copy_simulation as ctem_copy_simulation
from app.services.ctem.validation import validation_scenario as ctem_validation_scenario
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


def _inject(inject_id: str) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Inject {inject_id}",
        "inject_injector_contract": {"injector_contract_id": "contract-1", "injector_contract_platforms": []},
        "inject_content": {"asset_groups": ["windows-fleet"]},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [{"asset_group_id": "windows-fleet"}],
        "inject_tags": [],
        "inject_enabled": True,
        "inject_expectations": [{"expectation_type": "PREVENTION"}],
    }


class _OpenAEV:
    """Case scenario ``s1`` with two deciding injects; a copy POST is recorded."""

    def __init__(self) -> None:
        self.injects = {"a": _inject("a"), "b": _inject("b")}
        self.created: list[str] = []
        self.launched: list[str] = []
        self.writes: list[str] = []
        self.events: list[tuple[str, str]] = []

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            self.launched.append(parts[2])
            self.events.append(("launch", parts[2]))
            return _Resp({"simulation_id": f"sim-of-{parts[2]}"}), None
        if method == "post" and (path.endswith("/duplicate") or (len(parts) == 3 and parts[1] == "scenarios")):
            self.created.append(path)
            return _Resp({"scenario_id": "copy"}), None
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "Windows"}), None
        if method == "get" and len(parts) == 4:
            return _Resp(list(copy.deepcopy(self.injects).values())), None
        if method == "get" and len(parts) == 5:
            return _Resp(copy.deepcopy(self.injects[parts[4]])), None
        if method == "put" and len(parts) == 5:
            self.writes.append(path)
            body = kw["json"]
            stored = self.injects[parts[4]]
            stored["inject_assets"] = list(body["inject_assets"])
            stored["inject_asset_groups"] = list(body["inject_asset_groups"])
            return _Resp(stored), None
        if method == "put" and path.endswith("/activation"):
            self.writes.append(path)
            self.injects[parts[4]]["inject_enabled"] = kw["json"]["inject_enabled"]
            self.events.append(("enable" if kw["json"]["inject_enabled"] else "disable", parts[4]))
            return _Resp({}), None
        if method == "put":
            self.writes.append(path)
            return _Resp({}), None
        return _Resp({}), None


async def _launch(arguments: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c1", name="manage_openaev_scenario", arguments={"action": "launch", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


def _owners(monkeypatch: pytest.MonkeyPatch, cases: list[str]) -> None:
    async def launching(scenario_id: str) -> list[str]:
        return list(cases) if scenario_id == "s1" else []

    monkeypatch.setattr(ctem_copy_simulation, "launching_cases", launching)


async def test_a_case_sample_runs_the_case_scenario_in_place_on_the_sampled_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["h1", "h2"]})
    assert fake.created == []  # zero new scenarios
    assert fake.launched == ["s1"]  # the simulation's scenario is case.scenario
    for inject in fake.injects.values():
        assert inject["inject_assets"] == ["h1", "h2"] and inject["inject_asset_groups"] == []
    assert "Targets now on the case scenario: h1, h2" in answer


async def test_a_windows_sample_re_enables_the_linux_inject_so_a_full_scope_run_runs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4934 review (davidloiret): the injects a sample disabled are enabled again after the launch."""
    fake = _OpenAEV()
    fake.injects["a"]["inject_injector_contract"]["injector_contract_platforms"] = ["Windows"]
    fake.injects["b"]["inject_injector_contract"]["injector_contract_platforms"] = ["Linux"]
    monkeypatch.setattr(simulations, "_api", fake.api)
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["h1"]})
    assert fake.events == [("disable", "b"), ("launch", "s1"), ("enable", "b")]
    assert fake.injects["b"]["inject_enabled"] is True
    assert "Re-enabled after the sample: 1 inject(s) (b)" in answer
    fake.events.clear()
    await _launch({"scenario_id": "s1", "case_id": "case-1"})
    assert fake.events == [("launch", "s1")]  # full scope: both injects enabled, none disabled
    assert all(inject["inject_enabled"] for inject in fake.injects.values())


async def test_a_sample_retest_of_the_same_case_creates_no_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    for _ in range(2):
        await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["h1"]})
    assert fake.created == []
    assert fake.launched == ["s1", "s1"]


async def test_a_sample_outside_any_case_still_copies_and_never_writes_the_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _owners(monkeypatch, [])
    # The copy path itself is covered by its own tests; here the routing: a copy, never the original.
    answer = await _launch({"scenario_id": "s2", "asset_ids": ["h1"]})
    assert fake.created == ["/api/scenarios/s2"]
    assert "s2" not in fake.launched
    assert not any(w.startswith("/api/scenarios/s2/") for w in fake.writes)
    assert "in place" not in answer


async def test_a_sample_without_case_id_on_a_case_scenario_runs_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _owners(monkeypatch, ["case-1"])
    answer = await _launch({"scenario_id": "s1", "asset_ids": ["h1"]})
    assert fake.created == []
    assert fake.launched == ["s1"]
    assert "validation scenario of CTEM case case-1" in answer and "completed in place" in answer


async def test_a_sample_on_the_scenario_of_several_cases_is_refused_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _owners(monkeypatch, ["case-1", "case-2"])
    answer = await _launch({"scenario_id": "s1", "asset_ids": ["h1"]})
    assert "Nothing was launched" in answer and "case_id" in answer
    assert fake.created == [] and fake.launched == [] and fake.writes == []


async def test_a_default_launch_never_reads_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)

    async def boom(_: str) -> list[str]:
        raise AssertionError("the guard is read for a sample only")

    monkeypatch.setattr(ctem_copy_simulation, "launching_cases", boom)
    await _launch({"scenario_id": "s1"})
    assert fake.launched == ["s1"]


async def test_launching_cases_keeps_the_cases_that_still_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    open_case, closed_case = uuid.uuid4(), uuid.uuid4()

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

    async def owners(_db: Any, scenario_id: str, **_: Any) -> list[tuple[uuid.UUID, str]]:
        return [(open_case, "validating"), (closed_case, "accepted_risk")]

    from app.core import database

    monkeypatch.setattr(ctem_copy_simulation, "CASE_GUARD_ACTIVE", True)
    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(ctem_copy_simulation, "scenario_owners", owners)
    assert await ctem_copy_simulation.launching_cases("s1") == [str(open_case)]
    assert await ctem_copy_simulation.launching_cases("") == []
    monkeypatch.setattr(ctem_copy_simulation, "CASE_GUARD_ACTIVE", False)
    assert await ctem_copy_simulation.launching_cases("s1") == []


# --------------------------------------------------------------------------- the boot repair


class _Case:
    def __init__(self, validations: list[dict[str, Any]]) -> None:
        self.id = uuid.UUID("12345678-0000-0000-0000-000000000000")
        self.validations = validations


async def test_the_boot_repair_links_a_sample_copy_once_and_keeps_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctem_openaev_copy_repair, "flag_modified", lambda *_: None)

    async def read(path: str) -> Any:
        if path == "/api/exercises/sim-copy":
            return {"exercise_scenario": {"scenario_id": "copy-1"}}
        if path == "/api/exercises/sim-own":
            return {"exercise_scenario": {"scenario_id": "s1"}}
        return {"scenario_id": path.rsplit("/", 1)[-1], "scenario_name": "Coverage - sample ab12cd34 2026-12-10"}

    async def write(path: str, body: dict[str, Any]) -> str | None:
        raise AssertionError("a sample copy is linked, never renamed")

    case = _Case([{"provider": "openaev", "ref": "sim-own"}, {"provider": "openaev", "ref": "sim-copy"}])
    first = await ctem_openaev_copy_repair.repair_case(case, read, write, case_scenario_id="s1")  # type: ignore[arg-type]
    assert first == (1, 0)
    assert "copy_scenario_id" not in case.validations[0]
    assert case.validations[1]["copy_scenario_id"] == "copy-1"
    again = await ctem_openaev_copy_repair.repair_case(case, read, write, case_scenario_id="s1")  # type: ignore[arg-type]
    assert again == (0, 0)


def test_the_repair_version_is_bumped_so_the_next_boot_runs_it() -> None:
    assert ctem_openaev_copy_repair.UPGRADE_REPAIR_VERSION == "4934"
    assert ctem_openaev_copy_repair.UPGRADE_MARKER_KEY.endswith(":4934")


# --------------------------------------------------------------------------- the case page


def test_the_case_page_names_the_copy_the_newest_validation_ran() -> None:
    validations = [
        {"provider": "openaev", "ref": "sim-1", "copy_scenario_id": "copy-1"},
        {"provider": "openaev", "ref": "sim-2"},
        {"provider": "openaev", "ref": "sim-3", "copy_scenario_id": "copy-3"},
    ]
    assert ctem_validation_scenario.validation_copy_of(validations) == "copy-3"
    assert ctem_validation_scenario.validation_copy_of([{"ref": "sim-9"}]) is None
    assert ctem_validation_scenario.validation_copy_of(None) is None


def test_scenario_for_adds_the_validation_scenario_next_to_the_case_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    found = {
        "scenario_id": "s1",
        "name": "Coverage",
        "url": "https://aev.example.com/admin/scenarios/s1",
        "techniques_total": 2,
        "techniques_playable": 2,
        "techniques_missing": 0,
        "playable": True,
        "playable_tests": None,
        "at": None,
    }
    monkeypatch.setattr(ctem_validation_scenario, "scenario_of", lambda _events: found)
    view = SimpleNamespace(openaev=True)
    shown = ctem_validation_scenario.scenario_for([], view, [{"copy_scenario_id": "copy-1"}])
    assert shown is not None and shown["validation_scenario_id"] == "copy-1"
    same = ctem_validation_scenario.scenario_for([], view, [{"copy_scenario_id": "s1"}])
    assert same is not None and same["validation_scenario_id"] is None
    assert ctem_validation_scenario.scenario_for([], view)["validation_scenario_id"] is None  # type: ignore[index]
