# SPDX-License-Identifier: Apache-2.0

"""#6849 on PostgreSQL: a case's re-test is asked, launched once on its approval, and reported once."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.work_item import WorkItem
from app.services.builtin_tools.ctem_retest import RETEST_TOOL, build_retest_tools
from app.services.ctem.cases import case_asset_retire as ctem_case_asset_retire
from app.services.ctem.cases import openaev_events as case_events
from app.services.ctem.core.validation_contract import PASSED, RetestLaunch, RetestResult, RetestScope
from app.services.ctem.decisions import validation_leads
from app.services.ctem.reporting import scope_card_ask
from app.services.ctem.validation import copy_simulation as ctem_copy_simulation
from app.services.ctem.validation import retest
from app.services.ctem.validation import validation_scope_card as ctem_validation_scope_card
from tests import test_ctem_accepted_risk_tools_6744_postgres as risk_tools
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

world, desk = base.world, risk_tools.desk
FINDING, INTEGRATION = "sim-abc:1", str(uuid.uuid4())


class _Platform:
    """A platform whose answers the test sets; it counts what was really launched."""

    def __init__(self) -> None:
        self.launches: list[dict[str, Any]] = []
        self.assets: tuple[str, ...] = ("srv-a", "srv-z")
        self.answer = RetestLaunch(ref="run-1")

    async def scope(self, _token: str, evidence: dict[str, Any]) -> RetestScope:
        check = {"simulation_id": evidence["simulation_id"]}
        return RetestScope("every threat of the simulation Ransomware", self.assets, check)

    async def launch(self, _token: str, check: dict[str, Any]) -> RetestLaunch:
        self.launches.append(dict(check))
        return self.answer


class _Case:
    def __init__(self, desk: Any, platform: _Platform, case_id: uuid.UUID) -> None:
        self.desk, self.platform, self.id = desk, platform, case_id
        self.lifted = False

    async def call(self, finding: str = FINDING, who: str = "admin") -> Any:
        _, executor = build_retest_tools(user_id=str(self.desk.people[who]), agent_id=str(self.desk.agent))
        handler = executor.handler(RETEST_TOOL)
        assert handler is not None
        said = str(await handler(case_id=str(self.id), finding=finding))
        return json.loads(said) if said.startswith("{") else said

    async def runs(self) -> list[dict[str, Any]]:
        async with self.desk.world.sessions() as session:
            case = await session.get(CtemCase, self.id)
            return list(case.validations or [])

    async def items(self) -> list[WorkItem]:
        async with self.desk.world.sessions() as session:
            key = f"{retest.GATE_PREFIX}{self.id}"
            return list((await session.execute(select(WorkItem).where(WorkItem.correlation_key == key))).scalars())

    async def answer(self, option: str, label: str) -> None:
        async with self.desk.world.sessions() as session:
            key = f"{retest.GATE_PREFIX}{self.id}"
            item = (await session.execute(select(WorkItem).where(WorkItem.correlation_key == key))).scalars().one()
            item.payload = {**(item.payload or {}), "answer": {"option": option, "label": label}}
            item.needs_human, item.status = False, "open"
            await session.commit()


@pytest.fixture
async def case(desk: Any, monkeypatch: pytest.MonkeyPatch) -> _Case:
    platform = _Platform()
    signal = desk.world.signal(
        source_provider="picus",
        source_external_id=FINDING,
        state="case_opened",
        evidence={"integration_id": INTEGRATION, "simulation_id": "7", "assets": ["srv-a"]},
    )
    async with desk.world.sessions() as session:
        row = CtemCase(
            organization_id=desk.world.org,
            vertical="cyber",
            title="Ransomware reaches its objective",
            remediation_kind="config",
            keys=["config:asset/srv-a"],
            state="analyzing",
            state_since=base.NOW,
        )
        session.add(row)
        await session.flush()
        signal.case_id = row.id
        session.add(signal)
        await session.flush()
        session.add(CtemCaseIssue(case_id=row.id, source="signal", external_id=str(signal.id), open=True))
        await session.commit()
        built = _Case(desk, platform, row.id)

    async def _token(*_a: Any, **_k: Any) -> str:
        return "token"

    async def _waits(*_a: Any, **_k: Any) -> bool:
        return not built.lifted

    monkeypatch.setattr(ctem_copy_simulation, "CASE_GUARD_ACTIVE", True)
    monkeypatch.setattr(retest, "acting_token", _token)
    monkeypatch.setattr(ctem_case_asset_retire, "autonomy_waits", _waits)
    for module in ("app.services.ctem.core.validation_contract", "app.services.ctem.validation.retest"):
        monkeypatch.setattr(f"{module}.adapter_of", lambda _platform: platform)
    return built


async def test_a_waiting_gate_files_one_decision_and_starts_nothing(case: _Case) -> None:
    said = await case.call()
    assert said["started"] is False and said["assets_not_in_case"] == ["srv-z"]
    (item,) = await case.items()
    asked = (item.payload or {})[validation_leads.LAUNCH_KEY]
    assert item.needs_human and asked["assets"] == ["srv-a", "srv-z"]
    assert str(item.id) in await case.call()
    assert case.platform.launches == [] and await case.runs() == []


async def test_one_approval_starts_one_launch(case: _Case) -> None:
    await case.call()
    await case.answer("run", "Start the re-test")
    assert (await case.call())["started"] is True
    (entry,) = await case.runs()
    assert (entry["provider"], entry["ref"], entry["result"]) == ("picus", "run-1", "pending")
    assert entry["run"]["integration_id"] == INTEGRATION and entry["mitigation_only"] is True
    assert "already running" in await case.call()
    assert len(case.platform.launches) == 1


async def test_a_decline_starts_nothing_even_once_the_gate_is_lifted(case: _Case) -> None:
    await case.call()
    await case.answer("do_not_run", "Do not start it")
    case.lifted = True
    assert "without starting this re-test" in await case.call()
    assert case.platform.launches == []


async def test_the_card_gets_no_option_the_platform_cannot_honour(case: _Case, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _with_scopes(_db: Any, _key: object, ask: Any, **_kw: Any) -> Any:
        added = {"key": ctem_validation_scope_card.RESCOPE_KEY, "label": ctem_validation_scope_card.RESCOPE_LABEL}
        return {**ask, "options": [*ask["options"], added]}

    monkeypatch.setattr(scope_card_ask, "complete_gate_ask", _with_scopes)
    await case.call()
    (item,) = await case.items()
    assert [o["key"] for o in (item.ask or {})["options"]] == [retest.RUN, retest.DO_NOT_RUN]


async def test_an_answer_that_asks_for_another_scope_starts_nothing(case: _Case) -> None:
    await case.call()
    await case.answer(ctem_validation_scope_card.RESCOPE_KEY, ctem_validation_scope_card.RESCOPE_LABEL)
    assert "without starting this re-test" in await case.call()
    assert case.platform.launches == [] and await case.runs() == []


async def test_an_approval_does_not_cover_machines_added_since(case: _Case) -> None:
    await case.call()
    await case.answer("run", "Start the re-test")
    case.platform.assets = ("srv-a", "srv-z", "srv-new")
    assert (await case.call())["started"] is False
    assert case.platform.launches == []


async def test_a_launch_with_no_answer_is_never_sent_again(case: _Case) -> None:
    case.lifted, case.platform.answer = True, RetestLaunch(error="timed out", unknown=True)
    assert (await case.call())["started"] is None
    assert "already running" in await case.call()
    (entry,) = await case.runs()
    assert entry["run"]["state"] == "unknown" and len(case.platform.launches) == 1


async def test_a_refused_launch_leaves_no_run(case: _Case) -> None:
    case.lifted, case.platform.answer = True, RetestLaunch(error="Error: HTTP 403")
    assert "Nothing was launched" in await case.call()
    assert await case.runs() == []


async def test_a_person_without_the_right_starts_nothing(case: _Case) -> None:
    case.lifted = True
    assert isinstance(await case.call(who="nobody"), str)
    assert case.platform.launches == []


async def test_a_finished_run_raises_one_event_and_writes_no_verdict(
    case: _Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    raised: list[tuple[str, dict[str, Any]]] = []

    async def _publish(event: str, data: dict[str, Any], **_kw: Any) -> bool:
        raised.append((event, data))
        return True

    async def _read(*_a: Any) -> RetestResult:
        return RetestResult(PASSED, "a control holds")

    async def _yes(*_a: Any) -> bool:
        return True

    monkeypatch.setattr("app.services.platform_events.publish", _publish)
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(is_copilot_like=False))
    monkeypatch.setattr(retest, "read_result", _read)
    monkeypatch.setattr(retest, "_due", _yes)
    monkeypatch.setattr(case_events, "first_move", _yes)
    case.lifted = True
    await case.call()
    raised.clear()
    for _ in range(2):
        await retest.watch(time.monotonic() + 30)
    ((event, data),) = raised
    assert event == case_events.CASE_VALIDATION_FINISHED
    assert data["validation"] | {"detail": ""} == {
        "provider": "picus",
        "integration_id": INTEGRATION,
        "ref": "run-1",
        "result": "passed",
        "detail": "",
    }
    (entry,) = await case.runs()
    assert entry["result"] == "pending" and entry["run"]["reported"] == "passed"
    assert not retest.expired(entry["run"], datetime.now(UTC))
