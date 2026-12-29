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

"""#4819: a detection gap of a resolved case's own simulation lands in that case's history."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CLOSED_STATES, CtemCaseEvent
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.validation import copy_simulation as copy_sim
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

SIMULATION = "exercise-4819"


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
def validated(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    """The case names SIMULATION in its validations; the finder answers it as the store does."""
    env.case.validations = [{"provider": "openaev", "ref": SIMULATION}]
    env.lookups = []

    async def _for_ref(
        _db: object,
        *,
        organization_id: object,
        provider: str,
        ref: str,
        limit: int = 5,
        include_closed: bool = False,
    ) -> list[object]:
        env.lookups.append(include_closed)
        if (provider, ref) != ("openaev", SIMULATION):
            return []
        return [env.case.id] if include_closed or env.case.state not in CLOSED_STATES else []

    async def _no_scenario(_db: object, _simulation_id: str) -> None:
        return None

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    monkeypatch.setattr(copy_sim, "read_scenario", _no_scenario)
    return env


async def _propose(case_env: SimpleNamespace, simulation: str = SIMULATION) -> str:
    return await case_env.call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        simulation_id=simulation,
        decision_key=f"{desk.REMEDIATION_PREFIX}inj-1:host-1",
        inject_id="inj-1",
        asset_id="host-1",
        root_cause="no_rule",
        remediation="Onboard the host on the EDR.",
    )


def _gap_events(case_env: SimpleNamespace) -> list[CtemCaseEvent]:
    return [e for e in case_env.db.added if isinstance(e, CtemCaseEvent) and e.kind == view_of.DETECTION_GAP_KIND]


async def test_a_resolved_case_found_by_its_simulation_records_the_gap_and_files_no_item(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    env.case.state = "resolved"
    body = json.loads(await _propose(env))
    assert env.lookups == [True]
    assert body["case_id"] == str(env.case.id) and body["decision_item_id"] is None
    assert body["case_closed"] == "resolved"
    assert filed == []
    (event,) = _gap_events(env)
    assert json.loads(event.evidence)["closed_case_state"] == "resolved"
    assert env.case.state == "resolved" and env.db.commits == 1


async def test_the_same_call_on_an_open_case_files_the_decision_item(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    body = json.loads(await _propose(env))
    assert body["case_id"] == str(env.case.id) and body["decision_item_id"] == "item-1"
    assert "case_closed" not in body
    assert filed[0]["payload"]["ctem_case_id"] == str(env.case.id)
    case = json.loads(await env.call("get_ctem_case", case_id=str(env.case.id)))
    assert [g for g in case["detection_gaps"] if g["key"].startswith("host-1:")]


async def test_a_simulation_no_case_names_still_answers_no_case(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    env.case.state = "resolved"
    answer = await _propose(env, "exercise-unrelated")
    assert answer.startswith("No case")
    assert filed == [] and not _gap_events(env)
