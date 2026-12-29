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

"""#4384: a control a person accepted as unmet is honoured: a later simulation files no person card for it."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_history
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

SIMULATION = "exercise-7"
TECHNIQUE = "T1059.001"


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
    """The case validated by SIMULATION; the case events read back what the run wrote."""

    async def _for_ref(
        _db: object, *, organization_id: object, provider: str, ref: str, limit: int = 5, **_kw: object
    ) -> list[object]:
        return [env.case.id] if (provider, ref) == ("openaev", SIMULATION) else []

    def _written() -> list[CtemCaseEvent]:
        return [r for r in env.db.added if isinstance(r, CtemCaseEvent)]

    async def _events(_db: object, case_ids: list[object]) -> dict[object, list[object]]:
        return {cid: [e for e in _written() if e.case_id == cid] for cid in case_ids}

    async def _accepted(_db: object, *, organization_id: object, keys: Any) -> list[CtemCaseEvent]:
        wanted = set(keys)
        return [e for e in _written() if e.kind == view_of.ACCEPTED_CONTROL_KIND and e.from_value in wanted]

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(store, "accepted_control_events", _accepted)
    env.written = _written
    return env


async def _accept(case_env: SimpleNamespace, **kw: Any) -> str:
    args = {
        "action": "accept",
        "case_id": str(case_env.case.id),
        "asset_id": "host-1",
        "technique": TECHNIQUE,
        "missing": ["prevention"],
        "by": "soc lead",
        "evidence": "Detection-only fix chosen; prevention stays residual risk.",
        **kw,
    }
    answer: str = await case_env.call("record_ctem_case_detection_gap", **args)
    return answer


async def _propose(case_env: SimpleNamespace, **kw: Any) -> dict[str, Any] | str:
    args = {
        "action": "propose",
        "validation_provider": "openaev",
        "simulation_id": SIMULATION,
        "decision_key": f"{desk.REMEDIATION_PREFIX}inj-1:host-1",
        "inject_id": "inj-1",
        "asset_id": "host-1",
        "technique": TECHNIQUE,
        "root_cause": "no_rule",
        "remediation": "Block the encoded PowerShell on the EDR.",
        **kw,
    }
    answer: str = await case_env.call("record_ctem_case_detection_gap", **args)
    try:
        parsed: dict[str, Any] = json.loads(answer)
    except ValueError:
        return answer
    return parsed


async def test_an_accepted_prevention_gap_files_no_person_card(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811
    accepted = json.loads(await _accept(env))
    assert accepted["recorded"] == "accepted_control"
    assert accepted["accepted"] == [view_of.accepted_control_key("host-1", TECHNIQUE, "prevention")]

    # #5025: a prevention-only gap is no_response (its detection fired), never no_rule.
    answer = await _propose(env, root_cause="no_response", missing=["prevention"])
    assert isinstance(answer, dict)
    assert answer["recorded"] == "accepted_residual" and answer["decision_item_id"] is None
    assert filed == []
    kinds = [e.kind for e in env.written()]
    assert kinds == [view_of.ACCEPTED_CONTROL_KIND, view_of.ACCEPTED_RESIDUAL_KIND]


async def test_a_gap_on_a_control_nobody_accepted_still_asks_a_person(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811
    await _accept(env)
    # Detection is missing too and was never accepted: the person is asked.
    answer = await _propose(env, missing=["prevention", "detection"])
    assert isinstance(answer, dict) and answer["recorded"] == "detection_gap"
    assert len(filed) == 1
    # Another technique on the same asset is not covered either.
    await _propose(env, technique="T1003", root_cause="no_response", missing=["prevention"], inject_id="inj-2")
    assert len(filed) == 2


async def test_a_gap_without_missing_controls_keeps_todays_card(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811
    await _accept(env)
    answer = await _propose(env)
    assert isinstance(answer, dict) and answer["recorded"] == "detection_gap"
    assert len(filed) == 1


async def test_a_caseless_simulation_honours_the_acceptance_of_a_resolved_case(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811
    await _accept(env)
    env.case.state = "resolved"
    answer = await _propose(env, simulation_id="exercise-after-close", root_cause="no_response", missing=["prevention"])
    assert isinstance(answer, dict)
    assert answer["recorded"] == "accepted_residual" and answer["case_id"] == str(env.case.id)
    assert filed == []
    # Nothing accepted for this asset: the case-less answer is unchanged.
    other = await _propose(
        env, simulation_id="exercise-after-close", asset_id="host-9", root_cause="no_response", missing=["prevention"]
    )
    assert isinstance(other, str) and other.startswith("No case")


async def test_accept_records_a_persons_decision_only(validated: SimpleNamespace, filed: list[dict[str, Any]]) -> None:
    env = validated  # noqa: F811
    assert "by names the person" in await _accept(env, by="")
    assert "by names the person" in await _accept(env, evidence="")
    assert "accept needs" in await _accept(env, missing=[])
    assert "not bogus" in await _accept(env, missing=["bogus"])
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    assert "in the future" in await _accept(env, until=past)
    assert env.written() == [] and env.db.commits == 0


async def test_the_case_read_lists_the_accepted_controls(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811
    until = (datetime.now(UTC) + timedelta(days=30)).replace(microsecond=0)
    await _accept(env, until=until.isoformat())
    case = json.loads(await env.call("get_ctem_case", case_id=str(env.case.id)))
    [control] = case["accepted_controls"]
    assert control["control"] == "prevention" and control["technique"] == TECHNIQUE
    assert control["by"] == "soc lead" and control["active"] is True
    assert control["until"] == until.isoformat()


def test_an_expired_acceptance_no_longer_silences_the_gap() -> None:
    case_id, now = uuid.uuid4(), datetime.now(UTC)
    key = view_of.accepted_control_key("host-1", TECHNIQUE, "prevention")
    event = CtemCaseEvent(
        case_id=case_id,
        actor="a",
        kind=view_of.ACCEPTED_CONTROL_KIND,
        at=now - timedelta(days=10),
        from_value=key,
        to_value=(now - timedelta(days=1)).isoformat(),
        reason="residual",
        evidence=json.dumps({"asset_id": "host-1", "technique": TECHNIQUE, "control": "prevention", "by": "x"}),
    )
    assert view_of.accepted_residual([event], "host-1", TECHNIQUE, ["prevention"], now) == []
    assert view_of.accepted_controls_of([event], now)[0]["active"] is False
    renewed = CtemCaseEvent(
        case_id=case_id, actor="a", kind=view_of.ACCEPTED_CONTROL_KIND, at=now, from_value=key, to_value=None
    )
    assert view_of.accepted_residual([event, renewed], "host-1", TECHNIQUE.lower(), ["prevention"], now)


def test_the_new_kinds_join_the_audit_trail() -> None:
    assert audit.KIND_PHASE[view_of.ACCEPTED_CONTROL_KIND] == "remediation"
    assert audit.KIND_PHASE[view_of.ACCEPTED_RESIDUAL_KIND] == "remediation"
