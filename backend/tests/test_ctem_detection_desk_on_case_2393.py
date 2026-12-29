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

"""#2393: the detection desk proposes its gaps ON the CTEM case that launched the simulation."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent
from app.services.builtin_tools import CTEM_CASE_TOOL_NAMES
from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS
from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

SIMULATION = "exercise-7"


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
    """The case validated by the OpenAEV simulation SIMULATION."""

    async def _for_ref(
        _db: object, *, organization_id: object, provider: str, ref: str, limit: int = 5, **_kw: object
    ) -> list:
        return [env.case.id] if (provider, ref) == ("openaev", SIMULATION) else []

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    return env


async def _propose(case_env: SimpleNamespace, **kw: Any) -> str:
    decision_key = f"{desk.REMEDIATION_PREFIX}{kw.get('inject_id')}:{kw.get('asset_id')}"
    args = {
        "action": "propose",
        "validation_provider": "openaev",
        "simulation_id": SIMULATION,
        "decision_key": decision_key,
        **kw,
    }
    return await case_env.call("record_ctem_case_detection_gap", **args)


async def test_both_gaps_are_listed_on_the_case_with_draft_and_history(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    first = json.loads(
        await _propose(
            env,
            inject_id="inj-1",
            asset_id="host-1",
            technique="T1059.001",
            root_cause="no_rule",
            remediation="Deploy the drafted Sigma rule on the SIEM.",
            rule_draft="title: powershell encoded\ndetection: ...",
            rule_language="sigma",
        )
    )
    second = json.loads(
        await _propose(
            env,
            inject_id="inj-2",
            asset_id="host-1",
            root_cause="no_log",
            remediation="Repair the Splunk collector, silent for 3 weeks.",
        )
    )
    assert first["case_id"] == second["case_id"] == str(env.case.id)
    # Every desk item carries the case, under the desk's own key (the gate trigger takes it).
    assert [i["payload"]["ctem_case_id"] for i in filed] == [str(env.case.id)] * 2
    # #5659: an item is one fix (asset x remediation x root cause); #5206: the case first.
    from app.services.ctem.cases.detection_gap_merge import fix_fingerprint

    assert [i["correlation_key"] for i in filed] == [
        f"{desk.REMEDIATION_PREFIX}{env.case.id}:host-1:"
        f"{fix_fingerprint('Deploy the drafted Sigma rule on the SIEM.')}:no_rule",
        f"{desk.REMEDIATION_PREFIX}{env.case.id}:host-1:"
        f"{fix_fingerprint('Repair the Splunk collector, silent for 3 weeks.')}:no_log",
    ]
    assert all(i["needs_human"] is True and i["ask"]["recommendation"] == "done" for i in filed)
    assert "title: powershell encoded" in filed[0]["description"]

    case = json.loads(await env.call("get_ctem_case", case_id=str(env.case.id)))
    gaps = {g["key"]: g for g in case["detection_gaps"]}
    assert set(gaps) == {"host-1:T1059.001:no_rule", "host-1:inject-inj-2:no_log"}
    assert gaps["host-1:T1059.001:no_rule"]["root_cause"] == "no_rule"
    assert gaps["host-1:T1059.001:no_rule"]["rule_draft"].startswith("title: powershell encoded")
    assert gaps["host-1:T1059.001:no_rule"]["decision_item_id"] == "item-1"
    assert gaps["host-1:inject-inj-2:no_log"]["root_cause"] == "no_log"
    history = [h for h in case["history"] if h["kind"] == view_of.DETECTION_GAP_KIND]
    assert len(history) == 2


async def test_an_answer_on_the_case_is_recorded_in_its_history(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    await _propose(env, inject_id="inj-1", asset_id="host-1", root_cause="no_rule", remediation="Deploy it.")
    # The answer comes a moment later.
    answered = await env.call(
        "record_ctem_case_detection_gap",
        action="answer",
        case_id=str(env.case.id),
        inject_id="inj-1",
        asset_id="host-1",
        outcome="done",
        by="soc lead",
        # #6045: a Done on a no_rule gap names the rule read back in the EDR.
        rule_id="rule-1",
        evidence="rule-1 read back: enabled, query as approved.",
    )
    gap = json.loads(answered)["gap"]
    assert gap["answer"]["outcome"] == "done" and gap["answer"]["by"] == "soc lead"
    events = [e for e in env.db.added if isinstance(e, CtemCaseEvent) and e.kind == view_of.DETECTION_GAP_KIND]
    assert [e.to_value for e in events] == ["no_rule", "answered:done"]


async def test_a_caseless_simulation_keeps_todays_items(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    answer = await env.call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        decision_key=f"{desk.REMEDIATION_PREFIX}inj-9:host-9",
        simulation_id="exercise-without-case",
        inject_id="inj-9",
        asset_id="host-9",
        root_cause="no_rule",
    )
    assert answer.startswith("No case")
    assert filed == []
    assert not [e for e in env.db.added if isinstance(e, CtemCaseEvent)]


async def test_bad_arguments_write_nothing(validated: SimpleNamespace, filed: list[dict[str, Any]]) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    assert "inject_id" in await _propose(env, inject_id="", asset_id="host-1", root_cause="no_rule")
    assert "root_cause" in await _propose(env, inject_id="i", asset_id="a", root_cause="none")
    assert filed == [] and env.db.commits == 0


def test_detection_gaps_of_keeps_the_newest_proposal_and_its_answer() -> None:
    case_id, t0 = uuid.uuid4(), datetime.now(UTC)

    def ev(at: int, to: str, **kw: Any) -> CtemCaseEvent:
        return CtemCaseEvent(
            case_id=case_id,
            actor="a",
            kind="detection_gap",
            at=t0 + timedelta(seconds=at),
            from_value="i:a",
            to_value=to,
            **kw,
        )

    gaps = view_of.detection_gaps_of(
        [
            ev(2, "answered:declined", reason="bob"),
            ev(0, "no_log", evidence="{}"),
            ev(1, "no_rule", evidence=json.dumps({"rule_draft": "r"})),
        ]
    )
    assert len(gaps) == 1 and gaps[0]["root_cause"] == "no_rule" and gaps[0]["rule_draft"] == "r"
    assert gaps[0]["answer"]["outcome"] == "declined"
    assert audit.KIND_PHASE["detection_gap"] == "remediation"


def test_the_desk_binds_the_case_subset_only() -> None:
    orchestrator = next(a for a in desk.DETECTION_DESK_AGENTS if a["slug"] == desk.ORCHESTRATOR)
    assert "ctem" in orchestrator["builtin_tool_ids"]
    assert orchestrator["builtin_allowed_tools"]["ctem"] == ["get_ctem_case", "record_ctem_case_detection_gap"]
    # #5222: the inventory reads its persona cites, never an inventory write.
    assert orchestrator["builtin_allowed_tools"]["inventory"] == list(INVENTORY_QUERY_TOOLS)
    assert set(desk.CASE_TOOLS) <= set(CTEM_CASE_TOOL_NAMES)


@pytest.fixture
def carded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """create_work_item that validates the ask card as the real one does (#3333)."""
    from app.services import work_item as work_item_module
    from app.services.work_item_ask import normalize_ask

    created: list[dict[str, Any]] = []

    async def _create(**kw: Any) -> dict[str, str]:
        normalize_ask(kw.get("ask"))
        created.append(kw)
        return {"id": f"item-{len(created)}"}

    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    return created


async def test_a_remediation_naming_a_hex_id_records_the_gap_and_its_card(
    validated: SimpleNamespace, carded: list[dict[str, Any]]
) -> None:
    """#3333: the id stays in the description; the card keeps the readable sentences."""
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    remediation = "Deploy the drafted Sigma rule on the SIEM. Seen in simulation 9f3c2a7be41d."
    body = json.loads(
        await _propose(env, inject_id="inj-1", asset_id="host-1", root_cause="no_rule", remediation=remediation)
    )
    assert body["recorded"] == "detection_gap" and body["decision_item_id"] == "item-1"
    context = carded[0]["ask"]["context"]
    assert "9f3c2a7be41d" not in context and "Deploy the drafted Sigma rule" in context
    assert "9f3c2a7be41d" in carded[0]["description"]
    assert env.db.commits == 1


async def test_a_refused_decision_item_is_answered_plainly_and_writes_nothing(
    validated: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    from app.services import work_item as work_item_module

    async def _refuse(**_kw: Any) -> dict[str, str]:
        raise ValueError("ask.context is read by a person and holds a hexadecimal id")

    monkeypatch.setattr(work_item_module, "create_work_item", _refuse)
    answer = await _propose(env, inject_id="inj-1", asset_id="host-1", root_cause="no_rule", remediation="x")
    assert "refused" in answer and "hexadecimal id" in answer and "right now" not in answer
    assert "fail again" in answer and env.db.commits == 0


async def test_a_simulation_the_case_does_not_record_is_a_plain_mismatch(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    answer = await _propose(
        env, case_id=str(env.case.id), inject_id="inj-1", asset_id="host-1", root_cause="no_rule", remediation="x"
    )
    assert answer.startswith(f"Simulation {SIMULATION} is not a validation of case {env.case.id}")
    assert "record_ctem_case_validation" in answer
    assert filed == [] and env.db.commits == 0
    assert not [e for e in env.db.added if isinstance(e, CtemCaseEvent)]


async def test_a_simulation_the_case_records_is_accepted_with_the_case_named(
    validated: SimpleNamespace, filed: list[dict[str, Any]]
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    env.case.validations = [{"provider": "openaev", "ref": SIMULATION}]
    body = json.loads(
        await _propose(
            env, case_id=str(env.case.id), inject_id="inj-1", asset_id="host-1", root_cause="no_rule", remediation="x"
        )
    )
    assert body["case_id"] == str(env.case.id) and len(filed) == 1


async def test_a_failed_commit_withdraws_the_decision_item_and_names_the_failure(
    validated: SimpleNamespace, filed: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    from sqlalchemy.exc import OperationalError

    from app.services import work_item as work_item_module

    cancelled: list[tuple[str, str]] = []

    async def _complete(item_id: str, **kw: Any) -> dict[str, str]:
        cancelled.append((item_id, kw["status"]))
        return {"id": item_id}

    async def _fail() -> None:
        raise OperationalError("commit", {}, Exception("connection lost"))

    monkeypatch.setattr(work_item_module, "complete_work_item", _complete)
    monkeypatch.setattr(env.db, "commit", _fail)
    answer = await _propose(env, inject_id="inj-1", asset_id="host-1", root_cause="no_rule", remediation="x")
    assert "a database error" in answer and "withdrawn" in answer
    assert cancelled == [("item-1", "cancelled")]


def test_the_desk_never_accepts_a_failed_case_write() -> None:
    from pathlib import Path

    persona = (
        Path(desk.__file__).parent / "seed_data" / "agent_persona" / "openaev-detection-desk-orchestrator.md"
    ).read_text()
    assert "never a transient friction to accept and drop" in persona


def test_the_desk_prompts_name_the_case_tool() -> None:
    finished = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")
    assert "record_ctem_case_detection_gap" in finished["prompt"] and "no case" in finished["prompt"].lower()
