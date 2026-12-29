# SPDX-License-Identifier: Apache-2.0
"""A launch on assets moves a step's target type with its targets (xtm-one #6668).

A scanner contract picks its targets with ``target_selector``: ``assets``, ``asset-groups`` or
``manual`` (the inject's own ``targets`` list). Each value makes its own field mandatory, so a launch
that empties the asset groups and leaves ``asset-groups`` is refused by OpenAEV before any scan.

* ``asset-groups`` becomes ``assets``, on a case launch in place and on a sample copy.
* ``manual`` is never retargeted: in place the inject keeps its list and the answer names it; on a
  copy it is left out and named.
* An inject OpenAEV answers as not ready is named with its missing field; none ready: no launch.

HTTP is mocked with OpenAEV's own rule: the update of an inject answers ``inject_ready`` and
``inject_healthchecks``, and an inject that is not ready at the launch ends in ERROR.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev._common import inject_targets_line, target_selector
from app.integrations.providers.openaev.simulations import own_target_list, sample_targets_change
from app.integrations.providers.openaev.testing import readiness_line
from app.services.ctem.validation import copy_simulation as ctem_copy_simulation
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
EXPECTATIONS = [{"expectation_type": "DETECTION", "expectation_name": "Detection"}]
NUCLEI = {
    "target_selector": "asset-groups",
    "target_property_selector": "automatic",
    "template": "http/misconfiguration",
    "expectations": EXPECTATIONS,
}
NMAP = {
    "target_selector": "asset-groups",
    "target_property_selector": "automatic",
    "ports": "22,443",
    "expectations": EXPECTATIONS,
}
MANUAL = {"target_selector": "manual", "targets": "192.0.2.1,scan.example.com", "expectations": EXPECTATIONS}


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


def _inject(inject_id: str, content: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Step {inject_id}",
        "inject_injector_contract": {
            "injector_contract_id": f"contract-{inject_id}",
            "injector_contract_platforms": [],
        },
        "inject_content": copy.deepcopy(content),
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": ["group-g"],
        "inject_tags": [],
        "inject_enabled": True,
        "inject_depends_duration": 0,
        **extra,
    }


def _missing(row: dict[str, Any]) -> list[str]:
    """The mandatory fields OpenAEV finds empty, by the ``target_selector`` rule of the contract."""
    content = row["inject_content"]
    missing = [f for f in row.get("_always_missing", [])]
    selector = content.get("target_selector")
    if selector == "assets" and not row["inject_assets"]:
        missing.append("assets")
    if selector == "asset-groups" and not row["inject_asset_groups"]:
        missing.append("asset_groups")
    if selector == "manual" and not content.get("targets"):
        missing.append("targets")
    return missing


class _OpenAEV:
    """Scenario ``s1`` and its copy; an inject not ready when the scenario is launched ends in ERROR."""

    def __init__(self, *rows: dict[str, Any], reports_readiness: bool = True) -> None:
        self.scenarios = {"s1": {r["inject_id"]: r for r in rows}}
        self.reports_readiness = reports_readiness
        self.puts: list[tuple[str, dict[str, Any]]] = []
        self.launched: list[str] = []
        self.ran: dict[str, str] = {}

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            self.launched.append(parts[2])
            self.ran = {
                i: "ERROR" if _missing(r) else "SUCCESS"
                for i, r in self.scenarios[parts[2]].items()
                if r["inject_enabled"]
            }
            return _Resp({"simulation_id": "sim-1"}), None
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "Linux"}), None
        if method == "post" and len(parts) == 3 and parts[2] != "search":
            self.scenarios["copy"] = {
                f"copy-{k}": {**copy.deepcopy(v), "inject_id": f"copy-{k}"} for k, v in self.scenarios["s1"].items()
            }
            return _Resp({"scenario_id": "copy"}), None
        if parts[1] == "scenarios" and len(parts) >= 4 and parts[3] == "injects":
            return self._inject_call(method, parts, kw)
        if method == "delete":
            self.scenarios.pop(parts[2], None)
        return _Resp({}), None

    def _inject_call(self, method: str, parts: list[str], kw: dict[str, Any]) -> Any:
        rows = self.scenarios[parts[2]]
        if method == "get":
            # OpenAEV's scenario inject reads carry no readiness.
            return _Resp(copy.deepcopy(list(rows.values()) if len(parts) == 4 else rows[parts[4]])), None
        if method == "delete":
            rows.pop(parts[4])
            return _Resp({}), None
        row = rows[parts[4]]
        if parts[-1] == "activation":
            row["inject_enabled"] = kw["json"]["inject_enabled"]
            return _Resp({}), None
        self.puts.append((parts[4], copy.deepcopy(kw["json"])))
        row.update(copy.deepcopy(kw["json"]))
        row["inject_injector_contract"] = {
            "injector_contract_id": kw["json"]["inject_injector_contract"],
            "injector_contract_platforms": [],
        }
        answer = copy.deepcopy(row)
        if self.reports_readiness:
            missing = _missing(row)
            answer["inject_ready"] = not missing
            answer["inject_healthchecks"] = [
                {"type": f, "detail": "MANDATORY_CONTENT", "status": "ERROR", "field": f} for f in missing
            ]
        return _Resp(answer), None


@pytest.fixture(autouse=True)
def _no_owning_case(monkeypatch: pytest.MonkeyPatch) -> None:
    async def launching(_: str) -> list[str]:
        return []

    monkeypatch.setattr(ctem_copy_simulation, "launching_cases", launching)


async def _launch(monkeypatch: pytest.MonkeyPatch, fake: _OpenAEV, **arguments: Any) -> str:
    monkeypatch.setattr(simulations, "_api", fake.api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="c1",
            name="manage_openaev_scenario",
            arguments={"action": "launch", "scenario_id": "s1", "asset_ids": ["a1"], **arguments},
        )
    )
    assert not result.is_error, result.content
    return result.content


# ── the pure change ─────────────────────────────────────────────────────


@pytest.mark.parametrize("content", [NUCLEI, NMAP], ids=["nuclei", "nmap"])
def test_the_target_type_follows_the_assets_and_every_other_key_is_kept(content: dict[str, Any]) -> None:
    change = sample_targets_change({"inject_content": content}, ["a1"])
    assert change == {
        "inject_assets": ["a1"],
        "inject_asset_groups": [],
        "inject_content": {**content, "target_selector": "assets"},
    }
    assert content["target_selector"] == "asset-groups"  # the stored inject is never changed in place


def test_a_target_type_stored_as_a_list_is_read_as_its_value() -> None:
    """A contract writes its default as a list, and an older inject may still hold it that way."""
    change = sample_targets_change({"inject_content": {"target_selector": ["asset-groups"]}}, ["a1"])
    assert change["inject_content"] == {"target_selector": "assets"}
    listed = {"inject_content": {**MANUAL, "target_selector": ["manual"]}}
    assert own_target_list(listed) == ["192.0.2.1", "scan.example.com"]
    assert "Manual targets" in inject_targets_line({"inject_assets": [], **listed})
    assert target_selector({"target_selector": ["assets", "manual"]}) == ""


@pytest.mark.parametrize("selector", ["assets", "cidr"])
def test_another_target_type_is_left_as_stored(selector: str) -> None:
    change = sample_targets_change({"inject_content": {"target_selector": selector, "template": "t"}}, ["a1"])
    assert change == {"inject_assets": ["a1"], "inject_asset_groups": []}


def test_a_contract_that_only_offers_a_manual_list_is_untouched() -> None:
    assert sample_targets_change({"inject_content": MANUAL}, ["a1"]) == {}


def test_the_missing_field_is_read_from_the_healthchecks_of_an_update() -> None:
    answer = {
        "inject_ready": False,
        "inject_healthchecks": [
            {"type": "security_system_collector", "detail": "EMPTY", "status": "ERROR"},
            {"type": "unknown", "detail": "MANDATORY_CONTENT", "status": "ERROR", "field": "template"},
            {"type": "asset_groups", "detail": "MANDATORY_CONTENT", "status": "ERROR"},
        ],
    }
    assert readiness_line(answer).startswith("NOT READY: mandatory field(s) template, asset_groups ")


# ── a case launch, in place ─────────────────────────────────────────────


@pytest.mark.parametrize("content", [NUCLEI, NMAP], ids=["nuclei", "nmap"])
async def test_a_case_launch_runs_a_step_built_on_a_group(
    monkeypatch: pytest.MonkeyPatch, content: dict[str, Any]
) -> None:
    fake = _OpenAEV(_inject("scan", content))
    answer = await _launch(monkeypatch, fake, case_id="case-1")
    [(_, sent)] = fake.puts
    assert (sent["inject_assets"], sent["inject_asset_groups"]) == (["a1"], [])
    assert sent["inject_content"] == {**content, "target_selector": "assets"}
    assert fake.launched == ["s1"] and fake.ran == {"scan": "SUCCESS"}
    assert "1 inject(s) run on exactly 1 case asset(s) [a1], no asset group." in answer
    assert "- scan (Step scan): runs\n" in answer


async def test_a_manual_step_keeps_its_list_in_place_and_the_answer_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    off_platform = {"injector_contract_id": "c", "injector_contract_platforms": ["Windows"]}
    fake = _OpenAEV(_inject("scan", NUCLEI), _inject("own", MANUAL, inject_injector_contract=off_platform))
    before = copy.deepcopy(fake.scenarios["s1"]["own"])
    answer = await _launch(monkeypatch, fake, case_id="case-1")
    after = fake.scenarios["s1"]["own"]
    for key in ("inject_content", "inject_assets", "inject_asset_groups"):
        assert after[key] == before[key]
    assert fake.ran == {"scan": "SUCCESS", "own": "SUCCESS"}
    assert "1 inject(s) run on exactly 1 case asset(s) [a1]" in answer
    assert "1 inject(s) run on their own target list, not on the case assets" in answer
    assert "own (Step own): runs on its own target list (192.0.2.1, scan.example.com), not on the case assets" in answer
    assert "Not retargeted, each keeps its own target list: own." in answer


async def test_a_case_of_manual_steps_only_never_claims_the_case_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV(_inject("own", MANUAL))
    answer = await _launch(monkeypatch, fake, case_id="case-1")
    assert fake.launched == ["s1"]
    assert "run on exactly" not in answer and "Targets now on the case scenario" not in answer


async def test_a_step_still_not_ready_is_named_with_its_field_and_the_others_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _OpenAEV(_inject("scan", NUCLEI), _inject("bare", NMAP, _always_missing=["ports"]))
    answer = await _launch(monkeypatch, fake, case_id="case-1")
    assert fake.launched == ["s1"] and fake.ran == {"scan": "SUCCESS", "bare": "ERROR"}
    assert "1 inject(s) run on exactly 1 case asset(s)" in answer
    assert "1 inject(s) not ready, ended in ERROR by OpenAEV before they run" in answer
    assert "- bare (Step bare): NOT READY: mandatory field(s) ports " in answer
    assert "bare (Step bare): runs" not in answer


async def test_no_ready_step_launches_nothing_and_puts_the_scenario_back(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV(
        _inject("bare", NMAP, _always_missing=["ports"]),
        _inject("late", NMAP, _always_missing=["ports"]),
        _inject("other", NUCLEI),
    )
    answer = await _launch(monkeypatch, fake, case_id="case-1", inject_ids=["bare", "late"], stagger_seconds=60)
    rows = fake.scenarios["s1"]
    assert fake.launched == []
    assert "no inject is ready to run: bare (Step bare): NOT READY: mandatory field(s) ports " in answer
    assert "Nothing was launched" in answer and "Fill the missing field(s), then launch again." in answer
    assert "The case assets stay the targets of bare, late" in answer
    assert rows["other"]["inject_enabled"] is True  # disabled for the sample, enabled again
    assert [r["inject_depends_duration"] for r in rows.values()] == [0, 0, 0]


async def test_an_openaev_that_reports_no_readiness_launches_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV(_inject("scan", NUCLEI), reports_readiness=False)
    answer = await _launch(monkeypatch, fake, case_id="case-1")
    assert fake.launched == ["s1"] and "NOT READY" not in answer


async def test_the_retarget_holds_through_a_delay_restore_and_a_later_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV(_inject("first", NUCLEI), _inject("second", NMAP))
    answer = await _launch(monkeypatch, fake, case_id="case-1", stagger_seconds=60)
    assert "Delays restored after the spaced launch: 1 inject(s)" in answer

    def targets() -> list[tuple[str, list[str], list[str]]]:
        rows = fake.scenarios["s1"].values()
        return [(r["inject_content"]["target_selector"], r["inject_assets"], r["inject_asset_groups"]) for r in rows]

    assert targets() == [("assets", ["a1"], [])] * 2
    await _launch(monkeypatch, fake, case_id="case-1", asset_ids=["a1", "a2"])
    assert targets() == [("assets", ["a1", "a2"], [])] * 2
    assert fake.ran == {"first": "SUCCESS", "second": "SUCCESS"}


# ── a sample, on a copy ─────────────────────────────────────────────────


@pytest.mark.parametrize("content", [NUCLEI, NMAP], ids=["nuclei", "nmap"])
async def test_a_sample_copy_runs_a_step_built_on_a_group(
    monkeypatch: pytest.MonkeyPatch, content: dict[str, Any]
) -> None:
    fake = _OpenAEV(_inject("scan", content))
    answer = await _launch(monkeypatch, fake)
    row = fake.scenarios["copy"]["copy-scan"]
    assert (row["inject_assets"], row["inject_asset_groups"]) == (["a1"], [])
    assert row["inject_content"] == {**content, "target_selector": "assets"}
    assert fake.scenarios["s1"]["scan"]["inject_content"] == content
    assert fake.launched == ["copy"] and fake.ran == {"copy-scan": "SUCCESS"}
    assert "Injects the copy runs (1):" in answer


async def test_a_sample_copy_leaves_a_manual_step_out_and_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV(_inject("scan", NUCLEI), _inject("own", MANUAL))
    answer = await _launch(monkeypatch, fake)
    assert fake.ran == {"copy-scan": "SUCCESS"}
    assert "Left out of the copy" in answer
    assert "- own (Step own): it runs on its own target list (192.0.2.1, scan.example.com)" in answer


@pytest.mark.parametrize("arguments", [{}, {"inject_ids": ["own"]}], ids=["whole", "named"])
async def test_a_sample_of_manual_steps_only_is_refused_before_any_copy(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    fake = _OpenAEV(_inject("own", MANUAL))
    answer = await _launch(monkeypatch, fake, **arguments)
    assert "copy" not in fake.scenarios and fake.launched == []
    assert "Sample launch refused" in answer and "its own target list" in answer


async def test_a_sample_copy_names_a_step_not_ready_and_drops_a_copy_with_none_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _OpenAEV(_inject("scan", NUCLEI), _inject("bare", NMAP, _always_missing=["ports"]))
    answer = await _launch(monkeypatch, fake)
    assert "Injects the copy runs (1):" in answer
    assert "- bare (Step bare): NOT READY: mandatory field(s) ports " in answer

    alone = _OpenAEV(_inject("bare", NMAP, _always_missing=["ports"]))
    refused = await _launch(monkeypatch, alone)
    assert alone.launched == [] and "copy" not in alone.scenarios
    assert "Sample launch refused: no inject is ready to run: bare (Step bare): NOT READY" in refused
