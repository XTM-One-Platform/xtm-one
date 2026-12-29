# SPDX-License-Identifier: Apache-2.0
"""An inject disabled for safety is never re-enabled by adding a cleanup command alone (#6026).

* The stock completion of a scenario with ``disabled_techniques`` rebuilds those techniques as new
  safe-by-design payloads or keeps them disabled, not tested; it never says "re-enabled".
* An agent option that still re-enables them names the injects with their recorded reason and asks a
  confirmation, like the unsafe-step guard of #5091.
* The gate records the payload each disabled-for-safety inject carried at its filing; a #5431 launch that
  would enable one whose payload is unchanged (a cleanup command added) is refused and changes nothing;
  with a new payload (a new contract) it runs.

HTTP and the database are mocked.
"""

from __future__ import annotations

import copy
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.services.ctem.validation import copy_simulation as ctem_copy_simulation
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_DISABLED = {
    "techniques_total": 12,
    "techniques_playable": 8,
    "missing_techniques": ["T1486", "T1490"],
    "disabled_techniques": [
        {"id": "T1003.001", "reason": "downloads and runs a credential dumper from the internet"},
        {"id": "T1562.001", "reason": "removes the antimalware provider registry key"},
    ],
}
_STOP = {
    "question": "Run?",
    "options": [{"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."}],
    "recommendation": "c",
}


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _found(raw: dict[str, Any]) -> dict[str, Any]:
    db = _Db()
    case = SimpleNamespace(id=uuid.uuid4())
    scenario_mod.record_scenario(
        cast(Any, db), case, {"scenario_id": _SCENARIO_ID, "name": "Ransomware emulation", **raw}, actor="agent"
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    found = scenario_mod.scenario_of([row])
    assert found is not None
    return found


def test_the_completion_rebuilds_the_disabled_techniques_and_never_re_enables_them() -> None:
    out = scenario_mod.complete_ask(_STOP, _found(_DISABLED), None, "Ransomware")
    completion = next(o for o in out["options"] if o["label"] == "Complete the scenario, then validate")
    effect = completion["effect"]
    assert "T1003.001" in effect and "T1562.001" in effect
    assert "rebuilt as safe payloads" in effect and "kept disabled, not tested" in effect
    assert "re-enabled" not in effect and "cleanup command" not in effect


def test_a_card_filed_with_the_old_completion_text_gets_the_new_one() -> None:
    found = _found(_DISABLED)
    legacy = scenario_mod._legacy_completion_effect(found)
    assert legacy and "re-enabled once the healthcheck passes" in legacy
    stock = scenario_mod.completion_option(found)
    old = {**_STOP, "options": [*_STOP["options"], {"key": "k", "label": stock["label"], "effect": legacy}]}
    out = scenario_mod.complete_ask(old, found, None, "Ransomware")
    effects = " ".join(str(o.get("effect")) for o in out["options"])
    assert "re-enabled once the healthcheck" not in effects


def test_an_option_that_re_enables_them_names_the_reason_and_asks_a_confirmation() -> None:
    ask = {
        "question": "Run?",
        "options": [
            {
                "key": "a",
                "label": "Add a cleanup and re-enable the 2 injects",
                "effect": "Adds a cleanup command to both disabled injects and enables them again.",
            },
            {"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."},
        ],
        "recommendation": "a",
    }
    out = scenario_mod.complete_ask(ask, _found(_DISABLED), None, "Ransomware")
    option = next(o for o in out["options"] if o["label"].startswith("Add a cleanup"))
    assert option["confirm"] is True
    assert option["effect"].startswith(scenario_mod.REENABLE_LEAD)
    assert "credential dumper" in option["effect"] and "T1562.001" in option["effect"]


def test_an_option_that_keeps_them_disabled_is_not_guarded() -> None:
    ask = {
        "question": "Run?",
        "options": [
            {"key": "k", "label": "Keep them disabled", "effect": "The 2 injects are never re-enabled, not tested."},
            {"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."},
        ],
        "recommendation": "k",
    }
    out = scenario_mod.complete_ask(ask, _found(_DISABLED), None, "Ransomware")
    option = next(o for o in out["options"] if o["label"] == "Keep them disabled")
    assert not option.get("confirm")
    assert not str(option["effect"]).startswith(scenario_mod.REENABLE_LEAD)


def test_a_scenario_without_disabled_techniques_renders_as_before() -> None:
    found = _found({"techniques_total": 10, "techniques_playable": 8, "missing_techniques": ["T1003"]})
    assert scenario_mod.completion_option(found) == dict(scenario_mod.NOT_PLAYABLE_OPTIONS[0])
    assert scenario_mod._legacy_completion_effect(found) is None


def _row(inject_id: str, technique: str, *, enabled: bool, contract: str, content: Any = None) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Inject {inject_id}",
        "inject_enabled": enabled,
        "inject_attack_patterns": [technique],
        "inject_injector_contract": {"injector_contract_id": contract, "injector_contract_platforms": ["Windows"]},
        "inject_content": content or {},
    }


def test_the_gate_records_the_payload_of_each_inject_disabled_for_safety() -> None:
    found = _found(_DISABLED)
    rows = [
        _row("d1", "T1003.001", enabled=False, contract="mimikatz"),
        _row("d2", "T1562.001", enabled=False, contract="amsi-key"),
        _row("p1", "T1486", enabled=True, contract="encrypt"),
        _row("x1", "T1003.001", enabled=True, contract="other"),
    ]
    out = scenario_mod.safety_disabled_fingerprints(rows, found)
    assert set(out) == {"d1", "d2"}
    assert out["d1"]["contract"] == "mimikatz" and "credential dumper" in out["d1"]["reason"]
    assert scenario_mod.safety_fingerprints_of({scenario_mod.SAFETY_FINGERPRINTS_KEY: out}) == out
    assert scenario_mod.safety_fingerprints_of({}) is None


def test_same_payload_reads_the_contract_and_the_content() -> None:
    filed = scenario_mod.inject_fingerprint(_row("d1", "T1003.001", enabled=False, contract="c1", content={"a": 1}))
    assert scenario_mod.same_payload(filed, _row("d1", "T1003.001", enabled=False, contract="c1", content={"a": 1}))
    assert not scenario_mod.same_payload(filed, _row("d1", "T1003.001", enabled=False, contract="c2"))
    assert not scenario_mod.same_payload(filed, _row("d1", "T1003.001", enabled=False, contract="c1", content={"a": 2}))
    assert not scenario_mod.same_payload({"contract": None}, _row("d1", "T1003.001", enabled=False, contract="c1"))


def test_a_gate_filed_again_after_a_rebuild_keeps_the_payload_judged_unsafe() -> None:
    # The first gate recorded the unsafe payload; the operator rebuilt it (new contract) and filed again.
    found = _found(_DISABLED)
    first = scenario_mod.safety_disabled_fingerprints(
        [_row("d1", "T1003.001", enabled=False, contract="mimikatz")], found
    )
    rebuilt = _row("d1", "T1003.001", enabled=False, contract="safe-rebuild")
    fresh = scenario_mod.safety_disabled_fingerprints(
        [rebuilt, _row("d2", "T1562.001", enabled=False, contract="amsi-key")], found
    )
    carried = scenario_mod.carried_safety_fingerprints(first, fresh)
    assert carried["d1"]["contract"] == "mimikatz"
    assert carried["d2"]["contract"] == "amsi-key"
    # The launch compares the rebuilt inject with the unsafe payload: it runs.
    assert not scenario_mod.same_payload(carried["d1"], rebuilt)
    assert scenario_mod.carried_safety_fingerprints(None, fresh) == fresh


class _GateDb:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    async def execute(self, _stmt: Any) -> Any:
        return SimpleNamespace(scalar_one_or_none=lambda: self.payload)


async def test_the_earlier_gate_entries_are_read_from_the_newest_gate() -> None:
    entries = {"d1": {"contract": "mimikatz", "content": None}}
    db = cast(Any, _GateDb({scenario_mod.SAFETY_FINGERPRINTS_KEY: entries}))
    assert await scenario_mod._earlier_safety_fingerprints(db, "case-1") == entries
    assert await scenario_mod._earlier_safety_fingerprints(cast(Any, _GateDb(None)), "case-1") is None
    assert await scenario_mod._earlier_safety_fingerprints(cast(Any, None), "case-1") is None


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


def _inject(inject_id: str, *, enabled: bool, contract: str) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Inject {inject_id}",
        "inject_injector_contract": {"injector_contract_id": contract, "injector_contract_platforms": ["Windows"]},
        "inject_content": {"cleanup": "reg add ..."},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [{"asset_group_id": "fleet"}],
        "inject_tags": [],
        "inject_enabled": enabled,
        "inject_expectations": [{"expectation_type": "PREVENTION"}],
    }


class _OpenAEV:
    """Case scenario ``s1``: ``safe`` (enabled) and ``dump`` (approved, disabled for safety)."""

    def __init__(self, dump_contract: str) -> None:
        self.injects = {
            "safe": _inject("safe", enabled=True, contract="encrypt"),
            "dump": _inject("dump", enabled=False, contract=dump_contract),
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
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "Windows"}), None
        if method == "get" and len(parts) == 4:
            return _Resp(list(copy.deepcopy(self.injects).values())), None
        if method == "get" and len(parts) == 5:
            return _Resp(copy.deepcopy(self.injects[parts[4]])), None
        if method == "put" and path.endswith("/activation"):
            self.writes.append(path)
            self.injects[parts[4]]["inject_enabled"] = kw["json"]["inject_enabled"]
            return _Resp({}), None
        if method == "put" and len(parts) == 5:
            self.writes.append(path)
            body = kw["json"]
            stored = self.injects[parts[4]]
            stored["inject_assets"] = list(body["inject_assets"])
            stored["inject_asset_groups"] = list(body["inject_asset_groups"])
            stored["inject_enabled"] = body.get("inject_enabled", True) is not False
            return _Resp(stored), None
        if method in ("post", "put"):
            self.writes.append(path)
        return _Resp({}), None


def _gate(monkeypatch: pytest.MonkeyPatch, filed_contract: str) -> None:
    filed = scenario_mod.inject_fingerprint(_inject("dump", enabled=False, contract=filed_contract))

    async def approved_injects(case_id: str) -> list[str] | None:
        return ["safe", "dump"] if case_id == "case-1" else None

    async def filed_activations(case_id: str) -> dict[str, bool] | None:
        return {"safe": True, "dump": False} if case_id == "case-1" else None

    async def safety_fingerprints(case_id: str) -> dict[str, dict[str, Any]] | None:
        if case_id != "case-1":
            return None
        return {"dump": {**filed, "reason": "downloads and runs a credential dumper from the internet"}}

    monkeypatch.setattr(ctem_copy_simulation, "approved_injects", approved_injects)
    monkeypatch.setattr(ctem_copy_simulation, "filed_activations", filed_activations)
    monkeypatch.setattr(ctem_copy_simulation, "safety_fingerprints", safety_fingerprints)


async def _launch() -> str:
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
    return result.content


async def test_a_launch_never_enables_an_unchanged_inject_disabled_for_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV(dump_contract="mimikatz")
    monkeypatch.setattr(simulations, "_api", fake.api)
    _gate(monkeypatch, filed_contract="mimikatz")
    answer = await _launch()
    assert "disabled for safety is never enabled with its payload unchanged" in answer
    assert "inject dump (Inject dump)" in answer and "credential dumper" in answer
    assert "Nothing was changed or launched" in answer
    assert fake.launched == [] and fake.writes == []
    assert fake.injects["dump"]["inject_enabled"] is False


async def test_a_rebuilt_payload_runs_for_the_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV(dump_contract="lsass-marker")
    monkeypatch.setattr(simulations, "_api", fake.api)
    _gate(monkeypatch, filed_contract="mimikatz")
    await _launch()
    assert fake.launched == ["s1"]
    assert fake.enabled_at_launch == {"safe", "dump"}
    assert fake.injects["dump"]["inject_enabled"] is False
