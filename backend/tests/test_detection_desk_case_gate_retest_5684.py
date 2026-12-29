# SPDX-License-Identifier: Apache-2.0
"""A detection re-test of a step the case gate left out goes through the case's re-run gate (#5684, #5685).

The OpenAEV Detection desk filed a desk launch approval for an inject outside the injects its CTEM
case's re-run gate approved; the case launch guard (#5431) refuses that launch, so the approval was
spent and the re-test stalled with no owner. The acceptance tests of #5684:

* Re-test due on a case gate that approved [A, B] for a re-test needing X: the case's re-run gate is
  requested scoped to [X] and the re-test blocks on it; no desk launch card is filed.
* A desk launch card naming X for that scenario is refused at filing, naming the case gate path.
* Gate answered on a legacy desk card the guard refuses: the launch answer names the case gate to file,
  and the prompt files it and blocks the re-test on it.
* Once the scoped gate is answered, the case launch runs X.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.agents.retest_end_of_run import RETEST_CASE_GATE_RULE, RETEST_EXCLUDED_STEP_RULE
from app.integrations.providers.openaev import simulations
from app.services.ctem.validation import copy_simulation as copies
from app.services.ctem.validation import retest_launches as launches
from tests.test_ctem_case_sample_approved_injects_5431 import _launch, _OpenAEV

KEY = f"{desk.LAUNCH_PREFIX}s1:laptop"


def _case(monkeypatch: pytest.MonkeyPatch, approved: list[str] | None, owner: str | None = "agent-loop") -> None:
    async def cases(scenario_id: str) -> list[str]:
        return ["case-1"] if scenario_id == "s1" else []

    async def approved_injects(case_id: str) -> list[str] | None:
        return list(approved) if approved is not None and case_id == "case-1" else None

    async def gate_owner(case_id: str) -> str | None:
        return owner if case_id == "case-1" else None

    monkeypatch.setattr(copies, "launching_cases", cases)
    monkeypatch.setattr(copies, "approved_injects", approved_injects)
    monkeypatch.setattr(copies, "case_gate_owner", gate_owner)


def _prompt(name: str) -> str:
    return str(next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == name)["prompt"])


# --- 1. Re-test due: the case's gate, scoped to the step, never a desk launch card ----------------


def test_retest_due_requests_the_case_gate_scoped_to_the_step_and_blocks_on_it() -> None:
    prompt = _prompt("Re-test due")
    assert prompt.count(RETEST_CASE_GATE_RULE) == 1
    # The case rule comes before the desk launch card, which is for a gap with no case only.
    assert prompt.index(RETEST_CASE_GATE_RULE) < prompt.index(desk.LAUNCH_PREFIX)
    for words in (
        "ctem:validation: followed by the case id",
        "approved_inject_ids set to that inject",
        "block this re-test on it",
        "never a desk launch approval",
        "never an atomic test outside the case",
    ):
        assert words in RETEST_CASE_GATE_RULE
    # #5646's rule no longer proposes a desk launch decision for an excluded step.
    assert "propose instead a launch decision" not in RETEST_EXCLUDED_STEP_RULE
    assert "file the case's re-run gate again" in RETEST_EXCLUDED_STEP_RULE
    assert "unavailable with the reason" in RETEST_EXCLUDED_STEP_RULE


# --- 2. The filing guard ------------------------------------------------------------------------


async def test_a_desk_launch_card_naming_a_step_outside_the_case_gate_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _case(monkeypatch, ["a", "b"])
    refusal = await launches.case_launch_refusal(KEY, {"inject_ids": ["x"], "retest_ids": ["r1"]})
    assert refusal is not None
    assert "validation scenario of CTEM case case-1" in refusal
    assert "inject(s) x are outside that set" in refusal
    assert "ctem:validation:case-1" in refusal and "approved_inject_ids [x]" in refusal
    assert "owner_agent_id agent-loop" in refusal and "Nothing was filed." in refusal
    # The weekly scenario-only key is a case launch too.
    assert await launches.case_launch_refusal(f"{desk.LAUNCH_PREFIX}s1", {"approved_inject_ids": ["x"]})


async def test_the_filing_guard_lets_every_launchable_card_through(monkeypatch: pytest.MonkeyPatch) -> None:
    _case(monkeypatch, ["a", "b"])
    # Injects the gate approved, no inject named, another scenario, another key.
    assert await launches.case_launch_refusal(KEY, {"inject_ids": ["a"]}) is None
    assert await launches.case_launch_refusal(KEY, {"retest_ids": ["r1"]}) is None
    assert await launches.case_launch_refusal(f"{desk.LAUNCH_PREFIX}s2:laptop", {"inject_ids": ["x"]}) is None
    assert await launches.case_launch_refusal("ctem:validation:case-1", {"inject_ids": ["x"]}) is None
    # A case with no approved set keeps its path, as the launch does.
    _case(monkeypatch, None)
    assert await launches.case_launch_refusal(KEY, {"inject_ids": ["x"]}) is None


def test_create_work_item_refuses_before_any_write() -> None:
    from app.services import work_item

    source = inspect.getsource(work_item.create_work_item)
    assert "ctem_retest_launches.case_launch_refusal(key, payload)" in source
    assert source.index("case_launch_refusal(") < source.index("join_open_launch(")
    assert source.index("case_launch_refusal(") < source.index("item = WorkItem(")


def test_the_launch_key_and_injects_are_read_from_the_card() -> None:
    assert launches.scenario_of(KEY) == "s1"
    assert launches.scenario_of(f"{desk.LAUNCH_PREFIX}s1") == "s1"
    assert launches.scenario_of("openaev:detection-desk:retest:x") is None
    assert launches.named_injects({"inject_ids": ["x", " y "], "approved_inject_ids": ["x", "z"]}) == ["x", "y", "z"]
    assert launches.named_injects(None) == []


# --- 3. Gate answered on a legacy card the guard refuses -----------------------------------------


async def test_a_refused_case_launch_names_the_case_gate_to_file(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _case(monkeypatch, ["e01"])
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"], "inject_ids": ["e02"]})
    assert fake.launched == []
    assert "e02 are outside the injects the validation gate approved" in answer
    assert "File the case's re-run gate instead" in answer
    assert "ctem:validation:case-1" in answer and "approved_inject_ids [e02]" in answer
    assert "block the re-test on that gate" in answer


def test_gate_answered_never_ends_silently_on_the_refusal() -> None:
    prompt = _prompt("Gate answered")
    assert "outside the injects the validation gate approved" in prompt
    assert "file the case's re-run gate the answer names" in prompt
    assert "block every re-test the approval lists on it" in prompt


# --- 4. The scoped gate answered: the case launch runs the step ------------------------------------


async def test_the_scoped_gate_runs_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    _case(monkeypatch, ["e02"])
    answer = await _launch({"scenario_id": "s1", "case_id": "case-1", "asset_ids": ["laptop"], "inject_ids": ["e02"]})
    assert fake.launched == ["s1"] and fake.enabled_at_launch == {"e02"}
    assert "File the case's re-run gate" not in answer


def test_case_gate_request_names_the_path() -> None:
    line = copies.case_gate_request("c1", "s1", ["x", "x", "y"], None)
    assert "ctem:validation:c1" in line and "approved_inject_ids [x, y]" in line
    assert "validation_scenario_id s1" in line and "owned by the agent that runs the case's validation" in line


async def test_case_gate_owner_reads_nothing_when_the_guard_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copies, "CASE_GUARD_ACTIVE", False)
    assert await copies.case_gate_owner("case-1") is None
    monkeypatch.setattr(copies, "CASE_GUARD_ACTIVE", True)
    assert await copies.case_gate_owner("") is None


async def test_case_gate_owner_reads_the_newest_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class _Result:
        def all(self) -> list[Any]:
            # #6044: the owner of the answered gate item, never of a newer cancelled one.
            from types import SimpleNamespace

            return [
                SimpleNamespace(id="g2", status="cancelled", needs_human=False, payload={}, owner_agent_id="agent-9"),
                SimpleNamespace(
                    id="g1",
                    status="done",
                    needs_human=False,
                    payload={"answer": {"option": "A"}},
                    owner_agent_id="agent-7",
                ),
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

    monkeypatch.setattr(copies, "CASE_GUARD_ACTIVE", True)
    monkeypatch.setattr(database, "async_session", _Session)
    assert await copies.case_gate_owner("case-1") == "agent-7"
    assert "owner_agent_id" in seen[0] and "ORDER BY" in seen[0]
