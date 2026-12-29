# SPDX-License-Identifier: Apache-2.0
"""An in-place case launch runs only the injects its validation gate approved (#5431).

* 15 approved emulations built disabled for safety and one stray enabled inject: a sample launch
  runs the approved injects that match the sampled platform, enabled for this launch and disabled
  again after it; the stray inject is disabled for the launch, never run, and re-enabled after it.
* No approved inject runs on the sampled platform: refused, nothing changed or launched.
* ``inject_ids`` naming an inject outside ``approved_inject_ids``: refused, nothing changed.
* The approved set is read from the newest validation gate item of the case.

HTTP and the database are mocked.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.services.ctem.validation import copy_simulation as ctem_copy_simulation
from app.services.ctem.validation import validation_scenario as ctem_validation_scenario
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
APPROVED = [f"e{n:02d}" for n in range(15)]


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


def _inject(inject_id: str, *, enabled: bool, platforms: list[str]) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Inject {inject_id}",
        "inject_injector_contract": {
            "injector_contract_id": f"contract-{inject_id}",
            "injector_contract_platforms": platforms,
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
    """Case scenario ``s1``: 15 approved emulations (disabled), one stray enabled inject ``stray``."""

    def __init__(self, *, approved_platform: str = "Windows") -> None:
        self.injects = {i: _inject(i, enabled=False, platforms=[approved_platform]) for i in APPROVED}
        self.injects["stray"] = _inject("stray", enabled=True, platforms=["Windows"])
        self.launched: list[str] = []
        self.writes: list[str] = []
        self.enabled_at_launch: set[str] = set()

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            self.launched.append(parts[2])
            self.enabled_at_launch = {i for i, row in self.injects.items() if row["inject_enabled"]}
            return _Resp({"simulation_id": f"sim-of-{parts[2]}"}), None
        if method == "post":
            self.writes.append(path)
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
            stored["inject_enabled"] = body.get("inject_enabled", True) is not False
            return _Resp(stored), None
        if method == "put" and path.endswith("/activation"):
            self.writes.append(path)
            self.injects[parts[4]]["inject_enabled"] = kw["json"]["inject_enabled"]
            return _Resp({}), None
        if method == "put":
            self.writes.append(path)
        return _Resp({}), None


async def _launch(arguments: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c1", name="manage_openaev_scenario", arguments={"action": "launch", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


def _approve(monkeypatch: pytest.MonkeyPatch, ids: list[str] | None) -> None:
    async def approved(case_id: str) -> list[str] | None:
        return list(ids) if ids is not None and case_id == "case-1" else None

    monkeypatch.setattr(ctem_copy_simulation, "approved_injects", approved)


async def test_a_sample_runs_the_approved_emulations_never_the_stray_inject(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _approve(monkeypatch, APPROVED)
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"]})
    assert fake.launched == ["s1"]
    assert fake.enabled_at_launch == set(APPROVED)  # every approved emulation, never the stray one
    # After the launch: the approved injects back to disabled, the stray one enabled again.
    assert all(fake.injects[i]["inject_enabled"] is False for i in APPROVED)
    assert fake.injects["stray"]["inject_enabled"] is True
    assert "15 inject(s) run on exactly 1 case asset(s)" in answer
    assert "stray (Inject stray): disabled, not approved by the validation gate" in answer
    assert "Nothing outside the approved set runs" in answer
    assert "Disabled again after the launch: 15 approved inject(s)" in answer


async def test_approved_injects_off_the_sampled_platform_are_listed_with_their_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _OpenAEV()
    fake.injects["e00"]["inject_injector_contract"]["injector_contract_platforms"] = ["Linux"]
    monkeypatch.setattr(simulations, "_api", fake.api)
    _approve(monkeypatch, [*APPROVED, "gone"])
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"]})
    assert fake.enabled_at_launch == set(APPROVED) - {"e00"}
    assert "e00" in answer and "gone: not an inject of scenario s1" in answer
    assert fake.injects["e00"]["inject_enabled"] is False


async def test_no_compatible_approved_inject_refuses_with_nothing_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV(approved_platform="Linux")
    monkeypatch.setattr(simulations, "_api", fake.api)
    _approve(monkeypatch, APPROVED)
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"]})
    assert "no approved inject runs on the sampled assets' platforms" in answer
    assert "Nothing was changed or launched" in answer
    assert fake.launched == [] and fake.writes == []


async def test_inject_ids_outside_the_approved_set_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _approve(monkeypatch, APPROVED)
    answer = await _launch(
        {"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"], "inject_ids": ["e01", "stray"]}
    )
    assert "stray are outside the injects the validation gate approved" in answer
    assert "Nothing was changed or launched" in answer
    assert fake.launched == [] and fake.writes == []


async def test_named_approved_injects_run_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _approve(monkeypatch, APPROVED)
    await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"], "inject_ids": ["e01", "e02"]})
    assert fake.enabled_at_launch == {"e01", "e02"}
    assert all(fake.injects[i]["inject_enabled"] is False for i in APPROVED)
    assert fake.injects["stray"]["inject_enabled"] is True


async def test_a_case_without_an_approved_set_keeps_its_path(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _approve(monkeypatch, None)
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"]})
    assert fake.enabled_at_launch == {"stray"}
    assert "approved set" not in answer


def test_approved_inject_ids_reads_the_gate_payload() -> None:
    read = ctem_validation_scenario.approved_inject_ids
    assert read({"approved_inject_ids": ["a", " b ", "a", "", 3]}) == ["a", "b"]
    assert read({"approved_inject_ids": []}) is None
    assert read({"approved_inject_ids": "a"}) is None
    assert read({}) is None and read(None) is None


async def test_approved_injects_reads_the_newest_validation_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    seen: list[str] = []

    class _Result:
        def all(self) -> list[Any]:
            # #6044: the answered gate item binds the launch.
            return [
                SimpleNamespace(
                    id="g1",
                    status="done",
                    needs_human=False,
                    payload={"approved_inject_ids": ["e01"], "answer": {"option": "A"}},
                    owner_agent_id=None,
                )
            ]

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, query: Any) -> _Result:
            seen.append(str(query))
            return _Result()

    from app.core import database

    monkeypatch.setattr(ctem_copy_simulation, "CASE_GUARD_ACTIVE", True)
    monkeypatch.setattr(database, "async_session", _Session)
    assert await ctem_copy_simulation.approved_injects("case-1") == ["e01"]
    assert "correlation_key" in seen[0] and "ORDER BY" in seen[0]
    assert await ctem_copy_simulation.approved_injects("") is None
    monkeypatch.setattr(ctem_copy_simulation, "CASE_GUARD_ACTIVE", False)
    assert await ctem_copy_simulation.approved_injects("case-1") is None
