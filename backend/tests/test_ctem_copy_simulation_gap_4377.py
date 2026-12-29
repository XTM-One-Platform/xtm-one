# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#4377: a copy simulation of a case's validation scenario attaches its gaps to that case."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.validation import copy_simulation as copy_sim
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

ORIGINAL = "exercise-A"
COPY = "exercise-B"
SCENARIO = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def filed(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from app.services import work_item as work_item_module

    created: list[dict[str, Any]] = []

    async def _create(**kw: Any) -> dict[str, str]:
        created.append(kw)
        return {"id": f"item-{len(created)}"}

    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    return created


@pytest.fixture
def copied(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    """The case validated by ORIGINAL; COPY ran the same scenario outside the case's gate."""
    env.case.validations = [{"provider": "openaev", "ref": ORIGINAL}]
    env.owners = [(env.case.id, "remediating")]

    async def _for_ref(
        _db: object, *, organization_id: object, provider: str, ref: str, limit: int = 5, **_kw: object
    ) -> list:
        return [env.case.id] if (provider, ref) == ("openaev", ORIGINAL) else []

    async def _scenario(_db: object, simulation_id: str) -> str | None:
        return SCENARIO if simulation_id in (ORIGINAL, COPY) else None

    async def _owners(_db: object, scenario_id: str, *, organization_id: object = None) -> list:
        return list(env.owners) if scenario_id == SCENARIO else []

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    monkeypatch.setattr(copy_sim, "read_scenario", _scenario)
    monkeypatch.setattr(copy_sim, "scenario_owners", _owners)
    return env


async def _propose(case_env: SimpleNamespace, simulation: str, **kw: Any) -> str:
    args = {
        "action": "propose",
        "validation_provider": "openaev",
        "simulation_id": simulation,
        "decision_key": f"{desk.REMEDIATION_PREFIX}inj-1:host-1",
        "inject_id": "inj-1",
        "asset_id": "host-1",
        "root_cause": "no_rule",
        "remediation": "Deploy the drafted rule.",
        **kw,
    }
    return await case_env.call("record_ctem_case_detection_gap", **args)


async def test_a_copy_simulation_lists_its_gap_on_the_case_and_its_item_names_the_case(
    copied: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = copied  # noqa: F811 (the case tools' fixture, as copied)
    body = json.loads(await _propose(env, COPY))
    assert body["case_id"] == str(env.case.id) and body["decision_item_id"] == "item-1"
    # The item names the case, so the case's close cancels it (ctem_case_delete._belongs_to).
    assert filed[0]["payload"]["ctem_case_id"] == str(env.case.id)
    assert filed[0]["payload"]["simulation_id"] == COPY
    case = json.loads(await env.call("get_ctem_case", case_id=str(env.case.id)))
    # #4380: the gap is keyed per asset, technique and root cause (no technique named: the inject).
    (gap,) = [g for g in case["detection_gaps"] if g["key"].startswith("host-1:")]
    assert gap["simulation_id"] == COPY
    # A non-result reference: no validation result written, the state untouched.
    assert env.case.validations == [{"provider": "openaev", "ref": ORIGINAL}]
    assert env.case.state == "new"
    events = [e for e in env.db.added if isinstance(e, CtemCaseEvent) and e.kind == view_of.DETECTION_GAP_KIND]
    assert json.loads(events[0].evidence)["copy_of_scenario"] == SCENARIO


async def test_a_copy_named_with_its_case_id_is_accepted(copied: SimpleNamespace, filed: list[dict[str, Any]]) -> None:
    env = copied  # noqa: F811 (the case tools' fixture, as copied)
    body = json.loads(await _propose(env, COPY, case_id=str(env.case.id)))
    assert body["case_id"] == str(env.case.id) and len(filed) == 1


async def test_a_copy_of_a_closed_case_files_no_person_card(
    copied: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = copied  # noqa: F811 (the case tools' fixture, as copied)
    env.case.state = "resolved"
    env.owners = [(env.case.id, "resolved")]
    body = json.loads(await _propose(env, COPY))
    assert body["case_id"] == str(env.case.id) and body["decision_item_id"] is None
    assert body["case_closed"] == "resolved"
    assert filed == []
    events = [e for e in env.db.added if isinstance(e, CtemCaseEvent) and e.kind == view_of.DETECTION_GAP_KIND]
    assert len(events) == 1 and json.loads(events[0].evidence)["closed_case_state"] == "resolved"
    assert env.case.state == "resolved" and env.db.commits == 1


async def test_a_scenario_several_cases_ran_is_never_guessed(
    copied: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = copied  # noqa: F811 (the case tools' fixture, as copied)
    other = uuid.uuid4()
    env.owners = [(env.case.id, "remediating"), (other, "new")]
    answer = await _propose(env, COPY)
    assert "several cases ran" in answer and str(other) in answer and str(env.case.id) in answer
    assert filed == [] and env.db.commits == 0


async def test_an_unrelated_scenario_still_gets_no_case(copied: SimpleNamespace, filed: list[dict[str, Any]]) -> None:
    env = copied  # noqa: F811 (the case tools' fixture, as copied)
    answer = await _propose(env, "exercise-unrelated")
    assert answer.startswith("No case")
    assert filed == [] and not [e for e in env.db.added if isinstance(e, CtemCaseEvent)]


async def test_a_copy_of_a_scenario_another_case_ran_is_still_a_mismatch(
    copied: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = copied  # noqa: F811 (the case tools' fixture, as copied)
    env.owners = [(uuid.uuid4(), "new")]
    answer = await _propose(env, COPY, case_id=str(env.case.id))
    assert answer.startswith(f"Simulation {COPY} is not a validation of case {env.case.id}")
    assert filed == []


def _item(simulation: str | None, **payload: Any) -> SimpleNamespace:
    body = {"simulation_id": simulation, **payload} if simulation else dict(payload)
    return SimpleNamespace(payload=body, status="open", claimed_by_run_id=None)


def test_the_sweep_cancels_only_a_copy_of_one_closed_case() -> None:
    closed, open_case = uuid.uuid4(), uuid.uuid4()
    items = [_item("sim-closed"), _item("sim-open"), _item("sim-both"), _item("sim-unknown")]
    scenarios = {"sim-closed": "s1", "sim-open": "s2", "sim-both": "s3", "sim-unknown": None}
    owners = {
        "s1": [(closed, "resolved")],
        "s2": [(open_case, "remediating")],
        "s3": [(closed, "resolved"), (open_case, "remediating")],
    }
    decided = copy_sim.sweep_decisions(items, scenarios, owners)
    assert [(d[1], d[2], d[3]) for d in decided] == [(closed, "resolved", "sim-closed")]


def test_the_sweep_leaves_an_item_that_names_its_case_or_a_run_holds() -> None:
    assert not copy_sim._sweepable(_item("sim", ctem_case_id=str(uuid.uuid4())))
    assert not copy_sim._sweepable(_item(None))
    held = _item("sim")
    held.status, held.claimed_by_run_id = "in_progress", uuid.uuid4()
    assert not copy_sim._sweepable(held)
    assert copy_sim._sweepable(_item("sim"))


def test_a_sweep_pass_is_complete_only_when_it_read_every_simulation() -> None:
    assert copy_sim.sweep_complete({"items": 2, "simulations": 2, "cancelled": 1, "unread": 0, "skipped": 0})
    assert not copy_sim.sweep_complete({"simulations": 2, "unread": 1, "skipped": 0})
    assert not copy_sim.sweep_complete({"simulations": 200, "unread": 0, "skipped": 3})


@pytest.mark.parametrize(("unread", "marked"), [(0, True), (1, False)])
async def test_the_upgrade_marker_is_written_only_after_a_complete_pass(
    monkeypatch: pytest.MonkeyPatch, unread: int, marked: bool
) -> None:
    calls: list[str] = []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def scalar(self, *args: Any, **kwargs: Any) -> bool:
            return True

        async def execute(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def _sweep(db: Any) -> dict[str, int]:
        return {"items": 1, "simulations": 1, "cancelled": 0, "unread": unread, "skipped": 0}

    async def _not_done() -> bool:
        return False

    async def _mark() -> None:
        calls.append("marked")

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(copy_sim, "sweep_copy_gap_items", _sweep)
    monkeypatch.setattr(copy_sim, "_upgrade_done", _not_done)
    monkeypatch.setattr(copy_sim, "_mark_upgrade_done", _mark)
    totals = await copy_sim.run_upgrade_sweep()
    assert totals["unread"] == unread
    assert (calls == ["marked"]) is marked


def test_the_gap_prefix_is_the_desks() -> None:
    assert copy_sim.GAP_PREFIX == desk.REMEDIATION_PREFIX


def test_the_desk_prompt_says_a_copy_counts_and_a_closed_case_files_nothing() -> None:
    finished = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")
    assert "copy of a case's validation scenario" in finished["prompt"]
    assert "case is closed files no item" in finished["prompt"]
