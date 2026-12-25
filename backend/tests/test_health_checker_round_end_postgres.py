"""How a module checker's round reads once its run ended (#6570, dev-docs/platform-health.md 12.5).

A round stopped by the Module Analyst's ceiling ends its run ``completed`` with
``budget_exhausted``: its cycle closes ``budget_reached`` with the refusal's code, the
module card and the cycle's digest say the same, and a round that ended without its
check report never reads ``completed``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api.v1.platform_health_findings import LastInvestigation, health_overview
from app.core.config import settings
from app.llm.base import ChatMessage
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.health import HealthCycle
from app.models.health_cycle import HealthCycleRun
from app.models.health_module_analyst import HealthModuleCheckReport
from app.models.platform_registration import PlatformRegistration
from app.services.builtin_tools.health_orchestrator import _cycle_item
from app.services.health import cycles
from app.services.health import module_analyst_budget as mab
from app.services.health import module_analyst_ceiling as mac
from app.services.health.check_reports import playbook_check_ids
from app.services.health.settings import HealthModuleAnalystSettings
from tests.health_support import health_database, make_user

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")


async def _refused_call(sessions: Any, run_id: uuid.UUID, code: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """One model call of the run through the real wrapper, refused with *code*; its stop reason."""

    async def _reserve(*_args: Any, **_kwargs: Any) -> str:
        return code

    async def _price(_db: Any, _model: str) -> Any:
        return None if code == mac.REFUSED_NO_PRICE else SimpleNamespace()

    async def _settings(_db: Any) -> HealthModuleAnalystSettings:
        return HealthModuleAnalystSettings()

    monkeypatch.setattr(mab, "reserve", _reserve)
    monkeypatch.setattr(mac.ModuleAnalystCeilingLLM, "_priced", staticmethod(lambda _usage, price: price and 1))
    llm = mac.ModuleAnalystCeilingLLM(
        SimpleNamespace(),
        model="m",
        run_id=run_id,
        session_factory=sessions,
        price_resolver=_price,
        settings_loader=_settings,
    )
    response = await llm.chat([ChatMessage(role="user", content="x")])
    assert llm.refusal == code
    return str(response.stop_reason)


async def _ended_round(
    monkeypatch: pytest.MonkeyPatch, *, report: bool, refusal: str | None = None, stop_reason: str | None = None
) -> tuple[HealthCycle, dict[str, Any], LastInvestigation]:
    """One OpenCTI round whose run ended ``completed``, settled: its cycle, ``get_health_cycle``'s item, the card's line."""
    async with health_database() as sessions:
        async with sessions() as db:
            admin = make_user("admin", admin=True)
            db.add(admin)
            await db.flush()
            agent = Agent(id=uuid.uuid4(), name="Checker", user_id=admin.id, persona="You check.")
            registration = PlatformRegistration(
                id=uuid.uuid4(),
                platform_identifier="opencti",
                platform_url="https://cti.example.com",
                platform_title="OpenCTI",
                platform_version="6.9.0",
            )
            db.add_all([agent, registration])
            await db.flush()
            now = datetime.now(UTC)
            run = AssignmentRun(agent_id=agent.id, user_id=admin.id, status="running")
            cycle = HealthCycle(
                specialist="opencti_checker",
                trigger="schedule",
                target_type="module",
                target_id=registration.id,
                month=now.strftime("%Y-%m"),
            )
            db.add_all([run, cycle])
            await db.flush()
            db.add(HealthCycleRun(cycle_id=cycle.id, run_id=run.id, target_type="module", target_id=registration.id))
            if report:
                db.add(
                    HealthModuleCheckReport(
                        registration_id=registration.id,
                        cycle_id=cycle.id,
                        module="opencti",
                        started_at=now,
                        finished_at=now,
                        checks=[{"id": check, "verdict": "pass"} for check in playbook_check_ids("opencti")],
                        passed=len(playbook_check_ids("opencti")),
                        warned=0,
                        failed=0,
                        not_run=0,
                    )
                )
            await db.commit()
            run_id, cycle_id = run.id, cycle.id

        if refusal is not None:
            stop_reason = await _refused_call(sessions, run_id, refusal, monkeypatch)

        async with sessions() as db:
            ended = await db.get(AssignmentRun, run_id)
            assert ended is not None
            ended.status, ended.stop_reason, ended.completed_at = "completed", stop_reason, datetime.now(UTC)
            await db.commit()
            assert await cycles.settle_cycles(db) == 1

        async with sessions() as db:
            closed = await db.get(HealthCycle, cycle_id)
            assert closed is not None
            item = _cycle_item(closed, await db.get(HealthCycleRun, cycle_id), full=True)
            overview = await health_overview(user=admin, db=db)
        card = next(card for card in overview.modules if card.module == "opencti")
        assert card.last_investigation is not None
        return closed, item, card.last_investigation


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [mab.REFUSED_CYCLE_CEILING_REACHED, mab.REFUSED_CEILING_REACHED])
@pytest.mark.parametrize("report", [False, True])
async def test_a_round_stopped_by_its_ceiling_reads_budget_reached(
    monkeypatch: pytest.MonkeyPatch, code: str, report: bool
) -> None:
    # A report stored before the refused call stays recorded: the ceiling is said all the same (12.5).
    # A round stopped before its first verdict gets its report from the server (#6606).
    cycle, item, card = await _ended_round(monkeypatch, report=report, refusal=code)
    assert (cycle.status, cycle.stop_reason) == ("budget_reached", code)
    assert (card.status, card.report_recorded) == ("budget_reached", True)
    assert item["status"] == card.status
    assert {"what": "budget", "reason": code} in item["digest"]["skipped"]


@pytest.mark.asyncio
async def test_a_budget_stop_with_no_code_kept_still_reads_budget_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    cycle, item, card = await _ended_round(monkeypatch, report=False, stop_reason=mac.REFUSED_STOP_REASON)
    assert (cycle.status, cycle.stop_reason) == ("budget_reached", "budget_reached")
    assert item["status"] == card.status == "budget_reached"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [mab.REFUSED_CEILING_NOT_SET, mac.REFUSED_NO_PRICE])
async def test_a_ceiling_that_cannot_be_enforced_is_not_a_ceiling_reached(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    cycle, item, card = await _ended_round(monkeypatch, report=False, refusal=code)
    assert (cycle.status, cycle.stop_reason) == ("completed", code)
    assert item["status"] == card.status == "partial"
    assert {"what": "budget", "reason": code} in item["digest"]["skipped"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("report", "expected"), [(True, "completed"), (False, "partial")])
async def test_a_round_that_ended_by_itself_reads_completed_only_with_its_report(
    monkeypatch: pytest.MonkeyPatch, report: bool, expected: str
) -> None:
    cycle, item, card = await _ended_round(monkeypatch, report=report)
    assert (cycle.status, cycle.stop_reason) == ("completed", None)
    assert (card.status, card.report_recorded) == (expected, report)
    assert item["status"] == card.status
