# SPDX-License-Identifier: Apache-2.0
"""An inject enabled for one gate-approved case launch never stays enabled on the case scenario (#5482).

* ``manage_openaev_inject`` ``activation`` enabled=true on an inject of a case scenario: refused, nothing written.
* Disabling one, or enabling one of a scenario no case validates: written as before.
* An inject the gate was filed with disabled, enabled out of band before the launch: the launch leaves it
  disabled on the case scenario and names it; when approved it still runs for that launch.
* Every activation is read back after the launch and any drift from the state before the gate is restored.
* The validation gate records its scenario's activations at filing; the Gate answered wording forbids
  ``activation`` to prepare a launch and asks for the read-back.
* An inject retired by ``replace`` before, during or just after the launch is never enabled again, its
  "Replaced by" line is never erased, and its successor never runs without approval unnoticed (#6600).

HTTP and the database are mocked.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from app.agents import builtin_agents
from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev import injects as injects_module
from app.services.ctem.cases import decision_notes
from app.services.ctem.validation import copy_simulation as ctem_copy_simulation
from app.services.ctem.validation import validation_scenario as ctem_validation_scenario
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
        self.simulated: list[dict[str, Any]] = []
        #: What another run does right before or right after the first call of that (moment, method, path).
        self.meanwhile: dict[tuple[str, str, str], Callable[[], None]] = {}
        #: The inject ids whose own read fails from now on.
        self.unreadable: set[str] = set()

    def replace(self, old: str, new: str = "n") -> None:
        """What ``manage_openaev_inject`` replace writes: an enabled successor, the old one marked and disabled."""
        self.injects[new] = _inject(new, enabled=True)
        self.injects[old] |= {"inject_enabled": False, "inject_description": f"Replaced by {new} on 2026-12-24."}

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        self.meanwhile.pop(("before", method, path), lambda: None)()
        answer = await self._answer(method, path, **kw)
        self.meanwhile.pop(("after", method, path), lambda: None)()
        return answer

    async def _answer(self, method: str, path: str, **kw: Any) -> Any:
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            self.launched.append(parts[2])
            self.enabled_at_launch = {i for i, row in self.injects.items() if row["inject_enabled"]}
            self.simulated = [r | {"inject_id": f"sim-{i}"} for i, r in copy.deepcopy(self.injects).items()]
            for iid, on in self.drift_after_launch.items():
                self.injects[iid]["inject_enabled"] = on
            return _Resp({"simulation_id": f"sim-of-{parts[2]}"}), None
        if method == "post":
            return _Resp({}), None
        if method == "get" and path == "/api/exercises/sim-of-s1/injects":
            return _Resp(copy.deepcopy(self.simulated)), None
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "Windows"}), None
        if method == "get" and len(parts) == 4:
            return _Resp(list(copy.deepcopy(self.injects).values())), None
        if method == "get" and len(parts) == 5 and parts[4] in self.unreadable:
            return None, "read inject: 500"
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
            stored["inject_description"] = body.get("inject_description")  # a full PUT replaces every field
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


# --- an inject retired by replace, before, during or after the launch (#6600) -----------------

_POST = "/api/scenarios/s1/exercise/running"
_A = "/api/scenarios/s1/injects/a"


def _all_on() -> _OpenAEV:
    fake = _OpenAEV()
    fake.injects["a"]["inject_enabled"] = True
    return fake


async def _launch(monkeypatch: pytest.MonkeyPatch, fake: _OpenAEV, approved: list[str] | None, **extra: Any) -> str:
    monkeypatch.setattr(simulations, "_api", fake.api)
    _gate(monkeypatch, approved, None)
    arguments = {"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"], **extra}
    return await _call("manage_openaev_scenario", arguments)


def _on(fake: _OpenAEV) -> set[str]:
    return {i for i, row in fake.injects.items() if row["inject_enabled"]}


def _assert_a_stays_retired(fake: _OpenAEV) -> None:
    assert injects_module.superseded_by(fake.injects["a"]) == ("n", "2026-12-24")
    assert fake.injects["a"]["inject_enabled"] is False
    assert ("a", True) not in fake.activations


async def test_replace_between_the_read_and_the_retarget_put_is_not_erased(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _all_on()
    # c, not approved, is disabled after every plan read and before the first retarget PUT.
    fake.meanwhile[("after", "put", "/api/scenarios/s1/injects/c/activation")] = lambda: fake.replace("a")
    answer = await _launch(monkeypatch, fake, ["a", "b"])
    assert fake.launched == []
    _assert_a_stays_retired(fake)
    assert _on(fake) == {"b", "c", "n"}
    assert "since the launch was planned, inject a was replaced by n on 2026-12-24. Nothing was launched" in answer
    assert "every inject is back" not in answer and "match their state" in answer
    assert "2 of 3 inject(s) match" in answer and "Left disabled on purpose: a (replaced by n on 2026-12-24)" in answer


@pytest.mark.parametrize("old", ["a", "c"])
async def test_replace_before_the_post_launches_nothing(monkeypatch: pytest.MonkeyPatch, old: str) -> None:
    fake = _all_on()
    # After the last retarget PUT: the approved a, or c which this launch disabled for the sample.
    fake.meanwhile[("after", "put", "/api/scenarios/s1/injects/b")] = lambda: fake.replace(old)
    answer = await _launch(monkeypatch, fake, ["a", "b"])
    assert fake.launched == []
    assert _on(fake) == {"a", "b", "c", "n"} - {old}
    assert injects_module.superseded_by(fake.injects[old]) == ("n", "2026-12-24")
    assert "inject n (Inject n) was added" in answer and "Nothing was launched" in answer
    assert "The case assets stay the targets of a, b" in answer
    assert f"Left disabled on purpose: {old} (replaced by n on 2026-12-24)" in answer
    assert "Nothing outside the approved set runs" not in answer


async def test_replace_in_the_last_window_reports_the_successor_that_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _all_on()
    fake.meanwhile[("before", "post", _POST)] = lambda: fake.replace("a")  # after the last read
    answer = await _launch(monkeypatch, fake, ["a", "b"])
    assert fake.launched == ["s1"] and fake.enabled_at_launch == {"b", "n"}
    _assert_a_stays_retired(fake)
    assert "Inject n (Inject n), not in the approved set, was added while the launch ran: it runs in this" in answer
    assert "Inject a (Inject a) was replaced by n on 2026-12-24 while the launch ran: its copy does not run" in answer
    assert "Nothing outside the approved set runs" not in answer and "every inject is back" not in answer


async def test_replace_after_the_post_leaves_the_retired_inject_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _all_on()
    fake.meanwhile[("after", "post", _POST)] = lambda: fake.replace("a")
    answer = await _launch(monkeypatch, fake, ["a", "b"])
    assert fake.enabled_at_launch == {"a", "b"}
    _assert_a_stays_retired(fake)
    assert _on(fake) == {"b", "c", "n"}
    assert "its copy runs in this simulation" in answer and "it does not run in this simulation" in answer
    assert "Nothing outside the approved set runs" in answer
    assert "2 of 3 inject(s) match" in answer and "Left disabled on purpose: a (replaced by n on 2026-12-24)" in answer


async def test_replace_of_an_inject_disabled_for_the_sample_is_not_undone(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _all_on()
    fake.meanwhile[("after", "post", _POST)] = lambda: fake.replace("a")
    answer = await _launch(monkeypatch, fake, ["b"])
    assert fake.enabled_at_launch == {"b"}
    _assert_a_stays_retired(fake)
    assert _on(fake) == {"b", "c", "n"}
    assert "Re-enabled after the sample: 1 inject(s) (c)" in answer
    assert "Not re-enabled after the sample, retired on purpose: a (replaced by n on 2026-12-24)" in answer


async def test_replace_between_the_enable_read_and_its_write_is_put_back(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _all_on()
    fake.meanwhile[("after", "post", _POST)] = lambda: fake.meanwhile.update(
        {("after", "get", _A): lambda: fake.replace("a")}
    )
    answer = await _launch(monkeypatch, fake, ["b"])
    assert injects_module.superseded_by(fake.injects["a"]) == ("n", "2026-12-24")
    assert fake.injects["a"]["inject_enabled"] is False and fake.activations[-1] == ("a", False)
    assert "Left disabled on purpose: a (replaced by n on 2026-12-24)" in answer


@pytest.mark.parametrize("enabled", [True, False])
async def test_an_approved_inject_already_retired_is_refused(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    fake = _OpenAEV()
    fake.replace("a")
    fake.injects["a"]["inject_enabled"] = enabled
    answer = await _launch(monkeypatch, fake, ["a", "b"])
    assert "inject a (Inject a) was replaced by n on 2026-12-24: approve n" in answer
    assert fake.launched == [] and fake.activations == []
    assert "Nothing was changed or launched" in answer


@pytest.mark.parametrize(("approved", "runs"), [(["b"], {"b"}), (None, {"b", "c", "n"})])
async def test_a_retired_inject_found_enabled_is_not_run_nor_restored(
    monkeypatch: pytest.MonkeyPatch, approved: list[str] | None, runs: set[str]
) -> None:
    fake = _OpenAEV()
    fake.replace("a")
    fake.injects["a"]["inject_enabled"] = True
    answer = await _launch(monkeypatch, fake, approved)
    assert fake.launched == ["s1"] and fake.enabled_at_launch == runs
    _assert_a_stays_retired(fake)
    assert _on(fake) == {"b", "c", "n"}
    assert "- a (Inject a): disabled, replaced by n on 2026-12-24, retired on purpose, left disabled" in answer
    assert "3 of 4 inject(s) match their state before the gate. Left disabled on purpose: a" in answer


async def test_an_inject_that_cannot_be_read_is_never_enabled_blind(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _all_on()
    fake.meanwhile[("after", "post", _POST)] = lambda: fake.unreadable.add("a")
    answer = await _launch(monkeypatch, fake, ["b"])
    assert fake.launched == ["s1"]
    assert fake.injects["a"]["inject_enabled"] is False and ("a", True) not in fake.activations
    assert (
        "Activation restore after the launch FAILED for 1 inject(s): a (left disabled, it could not be read" in answer
    )
    assert "every inject is back" not in answer and "match their state" not in answer


async def test_a_planned_inject_unreadable_before_the_launch_stops_it(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _all_on()
    fake.meanwhile[("after", "put", "/api/scenarios/s1/injects/b")] = lambda: fake.unreadable.add("b")
    answer = await _launch(monkeypatch, fake, ["a", "b"])
    assert fake.launched == [] and _on(fake) == {"a", "b", "c"}
    assert "inject b could not be read again before the launch" in answer


async def test_replace_of_an_inject_built_disabled_stops_before_its_enable(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()  # a is approved and built disabled: this launch would enable it
    fake.meanwhile[("after", "put", _A)] = lambda: fake.replace("a")
    answer = await _launch(monkeypatch, fake, ["a"])
    assert fake.launched == []
    _assert_a_stays_retired(fake)
    assert _on(fake) == {"b", "c", "n"}
    assert "inject a was replaced by n on 2026-12-24" in answer


async def test_restoring_delays_keeps_a_replaced_inject_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _all_on()
    fake.meanwhile[("after", "post", _POST)] = lambda: fake.replace("b")
    answer = await _launch(monkeypatch, fake, ["a", "b"], stagger_seconds=60)
    assert "Delays restored after the spaced launch" in answer
    assert injects_module.superseded_by(fake.injects["b"]) == ("n", "2026-12-24")
    assert fake.injects["b"]["inject_enabled"] is False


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
        kind = decision_notes.SCENARIO_KIND

    async def events_of(db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {case_id: [_Event()]}

    async def creds(db: Any, user_id: str, provider: str, *, release: bool = True) -> Any:
        return "https://demo.openaev.io", {}

    async def api(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        assert path == "/api/scenarios/s1/injects"
        return _Resp([{"inject_id": "a", "inject_enabled": False}, {"inject_id": "b", "inject_enabled": True}]), None

    from app.integrations.providers.openaev import _common
    from app.services.ctem.core import product_credentials
    from app.services.ctem.scoping import case_history

    monkeypatch.setattr(case_history, "events_of", events_of)
    monkeypatch.setattr(ctem_validation_scenario, "scenario_of", lambda events: {"scenario_id": "s1"})
    monkeypatch.setattr(product_credentials, "user_creds", creds)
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
