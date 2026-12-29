# SPDX-License-Identifier: Apache-2.0
"""A case launch after an answered gate that approved no launch is refused (#6101).

* An empty ``approved_inject_ids`` or ``validation_scope: build`` on the newest answered gate: refused, no OpenAEV call.
* A gate with no list and no scope, a malformed list, or an empty list beside a run option: the launch's own path.
* A newer approved gate after a build gate: its injects bind the launch.
* A desk launch card of the case's scenario follows the same rule at filing.

HTTP and the database are mocked.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.openaev_detection_desk import LAUNCH_PREFIX
from app.integrations.providers.openaev import build_tools, simulations
from app.services.ctem.validation import copy_simulation as copies
from app.services.ctem.validation import retest_launches as launches
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
ITEM = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
NEWER = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5e"

_BUILD_CARD = {
    "options": [
        {"key": "A", "label": "Close the case as it stands", "effect": "Nothing is launched."},
        {"key": "B", "label": "Keep the case open and build the two missing tests", "effect": "Nothing runs now."},
    ]
}
_LAUNCH_CARD = {
    "options": [
        {"key": "A", "label": "Launch on the case assets", "effect": "Runs the scenario on 2 devices."},
        {"key": "B", "label": "Do not run and clean up", "effect": "Deletes the scenario."},
    ]
}


def _gate(payload: dict[str, Any], item_id: str = ITEM) -> SimpleNamespace:
    return SimpleNamespace(
        id=item_id,
        status="done",
        needs_human=False,
        payload={**payload, "answer": {"option": "B"}},
        owner_agent_id="agent-1",
    )


class _Resp:
    content = b"{}"

    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _OpenAEV:
    """Case scenario ``s1`` with two enabled injects, ``x`` and ``y``; every call and the injects launched."""

    def __init__(self) -> None:
        self.enabled = {"x": True, "y": True}
        self.calls: list[str] = []
        self.launched: list[set[str]] = []

    def _row(self, inject_id: str) -> dict[str, Any]:
        contract = {"injector_contract_id": f"contract-{inject_id}", "injector_contract_platforms": ["Windows"]}
        return {
            "inject_id": inject_id,
            "inject_title": f"Inject {inject_id}",
            "inject_injector_contract": contract,
            "inject_content": {},
            "inject_enabled": self.enabled[inject_id],
            "inject_expectations": [{"expectation_type": "PREVENTION"}],
        }

    async def api(self, _base: str, _headers: Any, method: str, path: str, _action: str, **kw: Any) -> Any:
        self.calls.append(f"{method} {path}")
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            self.launched.append({i for i, on in self.enabled.items() if on})
            return _Resp({"simulation_id": "sim-1", "exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.endswith("/injects"):
            return _Resp([self._row(i) for i in self.enabled]), None
        if len(parts) >= 5 and parts[4] in self.enabled:
            if method == "put":
                self.enabled[parts[4]] = kw["json"].get("inject_enabled", True) is not False
            return _Resp(self._row(parts[4])), None
        return _Resp({}), None


@pytest.fixture
def case(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The gate rows and the answered card a launch reads, and the OpenAEV that would run the launch."""
    from app.core import database

    state = SimpleNamespace(rows=[], card=_BUILD_CARD, unreadable=False, openaev=_OpenAEV())

    class _Result:
        def all(self) -> Any:
            return state.rows

        def scalar_one_or_none(self) -> Any:
            return state.card

    class _Session:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, query: Any) -> _Result:
            if state.unreadable and "decisions" in str(query):
                raise RuntimeError("database down")
            return _Result()

    monkeypatch.setattr(copies, "CASE_GUARD_ACTIVE", True)
    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(simulations, "_api", state.openaev.api)
    return state


async def _launch(**arguments: Any) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="c1",
            name="manage_openaev_scenario",
            arguments={"action": "launch", "scenario_id": "s1", "case_id": "case-1", **arguments},
        )
    )
    assert not result.is_error, result.content
    return result.content


@pytest.mark.parametrize(
    "payload",
    [
        {"approved_inject_ids": []},
        {"validation_scope": "build"},
        {"approved_inject_ids": [], "validation_scope": "build"},
    ],
)
async def test_a_launch_after_a_gate_that_approved_none_is_refused(
    case: SimpleNamespace, payload: dict[str, Any]
) -> None:
    case.rows = [_gate(payload)]
    whole = await _launch()
    assert whole.startswith("Refused:") and ITEM in whole
    assert "ctem:validation:case-1" in whole and "approved_inject_ids [the ids of the injects to run]" in whole
    assert "Nothing was changed or launched." in whole
    assert "approved_inject_ids [x]" in await _launch(inject_ids=["x"])
    assert case.openaev.calls == []


async def test_an_answered_card_that_cannot_be_read_never_opens_the_launch(case: SimpleNamespace) -> None:
    case.rows, case.unreadable = [_gate({"approved_inject_ids": []})], True
    assert (await _launch()).startswith("Refused:")
    case.unreadable, case.card = False, None
    assert (await _launch()).startswith("Refused:")
    assert case.openaev.calls == []


@pytest.mark.parametrize("payload", [{}, {"approved_inject_ids": "x"}, {"approved_inject_ids": [""]}])
async def test_a_gate_that_declares_nothing_keeps_the_launch(case: SimpleNamespace, payload: dict[str, Any]) -> None:
    case.rows = [_gate(payload)]
    assert "Launched scenario s1" in await _launch()
    assert case.openaev.launched == [{"x", "y"}]


async def test_a_run_option_beside_an_empty_list_keeps_the_launch(case: SimpleNamespace) -> None:
    case.rows, case.card = [_gate({"approved_inject_ids": []})], _LAUNCH_CARD
    assert "Launched scenario s1" in await _launch()
    assert case.openaev.launched == [{"x", "y"}]


async def test_a_run_option_never_lifts_a_build_gate(case: SimpleNamespace) -> None:
    case.rows, case.card = [_gate({"validation_scope": "build"})], _LAUNCH_CARD
    assert (await _launch()).startswith("Refused:")
    assert case.openaev.calls == []


async def test_a_newer_approved_gate_after_a_build_gate_binds_the_launch(case: SimpleNamespace) -> None:
    case.rows = [_gate({"approved_inject_ids": ["x"]}, NEWER), _gate({"validation_scope": "build"})]
    assert "Launched scenario s1" in await _launch()
    assert case.openaev.launched == [{"x"}]


async def test_a_desk_launch_card_follows_the_same_rule(case: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def launching_cases(_scenario: str) -> list[str]:
        return ["case-1"]

    monkeypatch.setattr(copies, "launching_cases", launching_cases)
    key = f"{LAUNCH_PREFIX}s1"
    payloads: list[dict[str, Any]] = [{"approved_inject_ids": []}, {"validation_scope": "build"}]
    for payload in payloads:
        case.rows = [_gate(payload)]
        refusal = await launches.case_launch_refusal(key, {"inject_ids": ["x"]})
        assert refusal is not None and "approved_inject_ids [x]" in refusal and "Nothing was filed." in refusal
    case.rows = [_gate({})]
    assert await launches.case_launch_refusal(key, {"inject_ids": ["x"]}) is None
