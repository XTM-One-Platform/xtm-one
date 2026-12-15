"""A re-test never re-enables an OpenAEV inject retired by 'replace' (#5478).

* 'replace' marks the old inject superseded in OpenAEV (description line and tag, disabled);
  get and list name superseded_by.
* A case launch whose approved set names a superseded inject refuses before any write and names
  the successor; the successor runs; an inject built disabled for safety still runs (#5431).
* The three re-test prompts carry the rule: resolve a disabled inject to its successor, never
  propose enabling one without its why, read the decisions before naming an inject.

HTTP and the database are mocked.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from app.agents import builtin_agents as ba
from app.agents.openaev_detection_desk import RETEST_PREFIX
from app.agents.retest_end_of_run import RETEST_RETIRED_INJECT_RULE
from app.integrations.providers.openaev import (build_tools, injects,
                                                simulations)
from app.services import ctem_copy_simulation
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


def _inject(inject_id: str, *, enabled: bool, description: str = "") -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Inject {inject_id}",
        "inject_description": description,
        "inject_injector_contract": {
            "injector_contract_id": f"contract-{inject_id}",
            "injector_contract_platforms": ["Windows"],
        },
        "inject_content": {},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [{"asset_group_id": "fleet"}],
        "inject_tags": [{"tag_id": "t-keep"}],
        "inject_enabled": enabled,
        "inject_expectations": [{"expectation_type": "PREVENTION"}],
    }


# --- replace marks the old inject ------------------------------------------------------------


class _ReplaceApi:
    def __init__(self) -> None:
        self.stored = _inject("old", enabled=True, description="Dumps browser credential stores")
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        base_url: str,
        headers: Any,
        method: str,
        path: str,
        action: str,
        *,
        json: Any = None,
        params: Any = None,
        **kw: Any,
    ) -> tuple[_Resp, None]:
        self.calls.append({"method": method, "path": path, "json": json})
        if method == "post" and path == "/api/tags/upsert":
            return _Resp({"tag_id": "t-superseded"}), None
        if method == "get" and path.startswith("/api/injector_contracts/"):
            return _Resp({"injector_contract_id": "c-safe", "injector_contract_content": "{}"}), None
        if method == "get" and path == "/api/scenarios/s1/injects":
            return _Resp([self.stored]), None
        if method == "get" and path == "/api/scenarios/s1/injects/old":
            return _Resp(copy.deepcopy(self.stored)), None
        if method == "post" and path == "/api/scenarios/s1/injects":
            return _Resp({"inject_id": "new", "inject_title": json["inject_title"], "inject_enabled": True}), None
        if method == "put" and path == "/api/scenarios/s1/injects/old":
            self.stored = {**self.stored, **{k: v for k, v in json.items() if k != "inject_tags"}}
            self.stored["inject_tags"] = [{"tag_id": t} for t in json.get("inject_tags", [])]
            return _Resp(self.stored), None
        if method == "put" and path.endswith("/old/activation"):
            self.stored["inject_enabled"] = json["inject_enabled"]
            return _Resp({}), None
        if method == "post" and path == "/api/scenarios/s1/injects/simple":
            # The real row shape (OpenAEV InjectOutput): no inject_description, tags as ids.
            row = {k: v for k, v in self.stored.items() if k != "inject_description"}
            row["inject_tags"] = [t["tag_id"] for t in self.stored.get("inject_tags", [])]
            return _Resp({"content": [row], "totalElements": 1}), None
        return _Resp({}), None


async def _inject_tool(monkeypatch: pytest.MonkeyPatch, api: Any, **arguments: Any) -> str:
    monkeypatch.setattr(injects, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c", name="manage_openaev_inject", arguments={"scope": "scenario", "parent_id": "s1", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


@pytest.mark.asyncio
async def test_replace_marks_the_old_inject_superseded_and_reads_name_the_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _ReplaceApi()
    content = await _inject_tool(monkeypatch, api, action="replace", inject_id="old", injector_contract_id="c-safe")

    assert "Old inject old marked superseded" in content
    found = injects.superseded_by(api.stored)
    assert found is not None and found[0] == "new"
    assert api.stored["inject_description"].startswith("Dumps browser credential stores\n\nReplaced by new on ")
    assert {t["tag_id"] for t in api.stored["inject_tags"]} == {"t-keep", "t-superseded"}
    assert api.stored["inject_enabled"] is False

    read = await _inject_tool(monkeypatch, api, action="get", inject_id="old")
    assert read.startswith("Superseded: replaced by new on ")
    assert "superseded_by=new" in read and "never re-enable it" in read

    listed = await _inject_tool(monkeypatch, api, action="list")
    assert "(id: old) enabled=False superseded_by=new (replaced on " in listed
    assert {"method": "get", "path": "/api/scenarios/s1/injects/old", "json": None} in api.calls


@pytest.mark.asyncio
async def test_list_reads_only_disabled_rows_whole_and_leaves_a_failed_read_unmarked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {"inject_id": "on", "inject_title": "On", "inject_enabled": True},
        {"inject_id": "off", "inject_title": "Off", "inject_enabled": False},
    ]
    gets: list[str] = []

    async def api(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        if method == "post" and path.endswith("/injects/simple"):
            return _Resp({"content": rows, "totalElements": 2}), None
        if method == "get":
            gets.append(path)
            return None, "get inject: 500"
        return _Resp({}), None

    listed = await _inject_tool(monkeypatch, api, action="list")
    assert gets == ["/api/scenarios/s1/injects/off"]
    assert "(id: off) enabled=False\n" in listed + "\n" and "superseded_by" not in listed


def test_an_inject_without_the_line_is_not_superseded() -> None:
    assert injects.superseded_by(_inject("x", enabled=False, description="Built disabled for safety")) is None
    assert injects.superseded_line({"inject_description": None}) == ""
    assert injects.superseded_by(None) is None


# --- a case launch refuses a superseded inject -----------------------------------------------

RETIRED = "Dumps browser credential stores\n\nReplaced by new on 2026-12-14."


class _LaunchApi:
    def __init__(self) -> None:
        self.injects = {
            "old": _inject("old", enabled=False, description=RETIRED),
            "new": _inject("new", enabled=True),
            "safe": _inject("safe", enabled=False, description="Built disabled for safety"),
        }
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


async def _launch(monkeypatch: pytest.MonkeyPatch, approved: list[str]) -> tuple[_LaunchApi, str]:
    fake = _LaunchApi()
    monkeypatch.setattr(simulations, "_api", fake.api)

    async def gate(case_id: str) -> list[str] | None:
        return list(approved) if case_id == "case-1" else None

    monkeypatch.setattr(ctem_copy_simulation, "approved_injects", gate)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="c1",
            name="manage_openaev_scenario",
            arguments={"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"]},
        )
    )
    assert not result.is_error, result.content
    return fake, result.content


@pytest.mark.asyncio
async def test_a_launch_approving_the_retired_inject_refuses_and_names_the_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, answer = await _launch(monkeypatch, ["old"])
    assert "inject old (Inject old) was replaced by new on 2026-12-14: approve new" in answer
    assert "Nothing was changed or launched" in answer
    assert fake.launched == [] and fake.writes == []
    assert fake.injects["old"]["inject_enabled"] is False


@pytest.mark.asyncio
async def test_a_launch_approving_the_successor_runs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, _ = await _launch(monkeypatch, ["new"])
    assert fake.launched == ["s1"]
    assert fake.enabled_at_launch == {"new"}


@pytest.mark.asyncio
async def test_an_inject_built_disabled_for_safety_still_runs_for_the_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, answer = await _launch(monkeypatch, ["safe"])
    assert fake.launched == ["s1"]
    assert fake.enabled_at_launch == {"safe"}
    assert fake.injects["safe"]["inject_enabled"] is False  # disabled again after the launch (#5431)
    assert "replaced by" not in answer


# --- the re-test prompts ---------------------------------------------------------------------


def test_every_retest_prompt_resolves_a_retired_inject_to_its_successor() -> None:
    prefixes = ("ctem:f1:retest:", "ctem:f2:retest:", RETEST_PREFIX)
    prompts = {
        (a.get("trigger_config") or {}).get("correlation_prefix"): a["prompt"]
        for a in ba.BUILTIN_ASSIGNMENTS
        if a.get("name") == "Re-test due"
    }
    for prefix in prefixes:
        assert prompts[prefix].count(RETEST_RETIRED_INJECT_RULE) == 1, prefix
    rule = RETEST_RETIRED_INJECT_RULE
    assert "superseded_by" in rule and "name its successor" in rule
    assert "same technique and asset in the same scenario" in rule
    assert "never the retired one" in rule
    assert "decisions already answered" in rule
    assert "Never propose to enable a disabled inject without stating why" in rule
    assert "replaced on the day" in prompts[RETEST_PREFIX]
