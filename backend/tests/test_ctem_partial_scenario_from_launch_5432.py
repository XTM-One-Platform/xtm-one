# SPDX-License-Identifier: Apache-2.0

"""#5432: a validation's partial_scenario counts the techniques of the injects the launch ran.

The launch window records the injects the simulation runs with their ATT&CK ids; the validation write
reads the window of the simulation it refers to (else the newest launch) and never reports the
scenario's playability as played. Without a launch record the note says the played set is unknown.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.ctem.validation import validation_window as window_mod

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _techniques(n: int, start: int = 1000) -> list[str]:
    return [f"T{start + i}" for i in range(n)]


def _scenario(raw: dict[str, Any]) -> Any:
    db = _Db()
    scenario_mod.record_scenario(
        cast(Any, db), SimpleNamespace(id=uuid.uuid4()), {"scenario_id": _SCENARIO_ID, **raw}, actor="agent"
    )
    (row,) = db.added
    row.at = _NOW - timedelta(hours=1)
    return row


def _window(simulation_id: str, ran: list[str], plan: list[str], *, at: datetime = _NOW) -> Any:
    evidence = {
        "simulation_id": simulation_id,
        "scenario_id": _SCENARIO_ID,
        "injects": [{"id": f"inj-{t}", "techniques": [t]} for t in ran],
        "techniques": sorted(ran),
        "plan_techniques": sorted(plan),
    }
    return SimpleNamespace(
        kind=window_mod.HISTORY_KIND, at=at, issue=f"openaev:{simulation_id}", evidence=json.dumps(evidence)
    )


def test_one_inject_of_a_16_of_18_scenario_played_one_technique() -> None:
    plan = _techniques(18)
    scenario = _scenario({"techniques_total": 18, "techniques_playable": 16, "missing_techniques": plan[16:]})
    partial = scenario_mod.partial_validation([scenario, _window("sim-1", plan[:1], plan)], "sim-1")
    assert partial is not None
    assert (partial["played"], partial["total"]) == (1, 18)
    assert len(partial["ids"]) == 17 and plan[0] not in partial["ids"]
    assert partial["conclusive"] is False
    assert partial["note"].startswith("partial scenario: 1 of 18 techniques played")


def test_a_full_launch_of_a_fully_playable_scenario_is_not_partial() -> None:
    plan = _techniques(10)
    scenario = _scenario({"techniques_total": 10, "techniques_playable": 10})
    assert scenario_mod.partial_validation([scenario, _window("sim-2", plan, plan)], "sim-2") is None


def test_a_sample_of_3_of_a_fully_playable_10_is_partial() -> None:
    plan = _techniques(10)
    scenario = _scenario({"techniques_total": 10, "techniques_playable": 10})
    partial = scenario_mod.partial_validation([scenario, _window("sim-3", plan[:3], plan)], "sim-3")
    assert partial is not None
    assert "3 of 10 techniques played" in partial["note"]
    assert partial["ids"] == plan[3:] and partial["conclusive"] is False


def test_the_window_of_the_referenced_simulation_wins_over_a_newer_one() -> None:
    plan = _techniques(10)
    scenario = _scenario({"techniques_total": 10, "techniques_playable": 10})
    old = _window("sim-a", plan[:3], plan, at=_NOW - timedelta(minutes=30))
    new = _window("sim-b", plan, plan)
    partial = scenario_mod.partial_validation([scenario, old, new], "sim-a")
    assert partial is not None and partial["played"] == 3
    # #5574: a ref that matches no launch never reads the newest launch: the played set is unknown.
    unknown = scenario_mod.partial_validation([scenario, old, new], "unknown")
    assert unknown is not None and unknown["played"] is None and "played set unknown" in unknown["note"]


def test_incompatible_only_gap_keeps_the_result() -> None:
    plan = _techniques(18)
    scenario = _scenario({"techniques_total": 18, "techniques_playable": 16, "incompatible_techniques": plan[16:]})
    partial = scenario_mod.partial_validation([scenario, _window("sim-4", plan[:16], plan)], "sim-4")
    assert partial is not None
    assert partial["played"] == 16 and partial["conclusive"] is None


def test_a_window_without_injects_says_the_played_set_is_unknown() -> None:
    scenario = _scenario({"techniques_total": 10, "techniques_playable": 6, "missing_techniques": ["T1003"]})
    legacy = SimpleNamespace(
        kind=window_mod.HISTORY_KIND, at=_NOW, issue="openaev:sim-5", evidence=json.dumps({"simulation_id": "sim-5"})
    )
    partial = scenario_mod.partial_validation([scenario, legacy], "sim-5")
    assert partial is not None and "played set unknown" in partial["note"]


@pytest.mark.asyncio
async def test_the_launch_records_the_injects_the_simulation_runs() -> None:
    reads: list[str] = []

    async def read(path: str) -> Any:
        reads.append(path)
        if path == "/api/exercises/sim-9/injects":
            return [
                {
                    "inject_id": "i1",
                    "inject_enabled": True,
                    "inject_attack_patterns": [{"attack_pattern_external_id": "t1059.001"}],
                },
                {"inject_id": "i2", "inject_enabled": False, "inject_attack_patterns": ["T1003"]},
                {"inject_id": "i3", "inject_enabled": True, "inject_injector_contract": "c-1"},
            ]
        if path == "/api/injector_contracts/c-1":
            return {"injector_contract_attack_patterns_external_id": ["T1021.001"]}
        raise AssertionError(path)

    ran = await window_mod.ran_injects(read, "sim-9")
    assert ran == [{"id": "i1", "techniques": ["T1059.001"]}, {"id": "i3", "techniques": ["T1021.001"]}]


@pytest.mark.asyncio
async def test_unreadable_simulation_injects_record_nothing() -> None:
    async def read(_path: str) -> Any:
        return None

    assert await window_mod.ran_injects(read, "sim-x") is None
