"""A module check round keeps every verdict it reached (#6606, dev-docs/platform-health.md 12.2, 12.5, 13.6).

The checker stores its verdicts as it reaches them, merged by check id; once the cycle is
closed the server adds the checks never reported as ``not_run``, whatever ended the round.
The model is stubbed: the report write, the settling and the trigger pass are the real ones.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.core.config import settings
from app.models.assignment import AssignmentRun
from app.models.health import HealthCycle
from app.models.health_analysis import HealthModuleAnalystSpend
from app.models.health_check import STATUS_OPEN, STATUS_RESOLVED, HealthCheckFinding
from app.models.health_cycle import HealthCycleRun, HealthSignalState
from app.models.health_module_analyst import HealthModuleCheckReport
from app.models.integration import Integration
from app.models.platform_registration import PlatformRegistration
from app.services import assignment_engine
from app.services.builtin_tools import health_modules
from app.services.health import budget, check_reports, cycles, fleet_seed, module_analyst
from app.services.health import module_analyst_budget as mab
from app.services.health import module_analyst_ceiling as mac
from app.services.health.access import Reader
from app.services.health.identity import HealthPrincipal
from app.services.run_outcome import outcome_of
from tests.health_support import configure, health_database, make_agent, make_user

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 22, 6, 0, tzinfo=UTC)
PLAYBOOK = check_reports.playbook_check_ids("opencti")


@pytest.fixture(autouse=True)
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")

    async def _no_gate(_db: Any) -> None:
        return None

    monkeypatch.setattr(budget, "_gate", _no_gate)


class _Round:
    """One OpenCTI round under way: what its checker records, and how it ends."""

    def __init__(self, sessions: Any) -> None:
        self.sessions = sessions
        self.registration_id, self.cycle_id, self.run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        self.agent_id = uuid.uuid4()

    async def open(self) -> _Round:
        async with self.sessions() as db:
            owner = make_user("owner", admin=True)
            db.add(owner)
            await db.flush()
            agent = make_agent(owner, "checker")
            agent.id = self.agent_id
            db.add(agent)
            db.add(
                PlatformRegistration(
                    id=self.registration_id,
                    platform_identifier="opencti",
                    platform_url="https://cti.example.com",
                    platform_title="OpenCTI",
                    platform_version="7.0.0",
                )
            )
            await db.flush()
            db.add(AssignmentRun(id=self.run_id, agent_id=agent.id, user_id=owner.id, status="running"))
            db.add(
                HealthCycle(
                    id=self.cycle_id,
                    specialist="opencti_checker",
                    trigger="schedule",
                    target_type="module",
                    target_id=self.registration_id,
                    month="2026-11",
                )
            )
            await db.flush()
            db.add(
                HealthCycleRun(
                    cycle_id=self.cycle_id, run_id=self.run_id, target_type="module", target_id=self.registration_id
                )
            )
            await db.commit()
        return self

    async def record(self, *checks: tuple[str, str]) -> dict[str, Any]:
        reader = Reader(
            user=None,
            principal=HealthPrincipal(agent_id=self.agent_id, role="opencti_checker"),
            scope=type("Scope", (), {"opted_out_user_ids": frozenset()})(),
            cycle_id=self.cycle_id,
        )
        entries = [
            {"id": check, "verdict": verdict, "recommendation": "Fix it.", "reason": "No tool."}
            for check, verdict in checks
        ]
        async with self.sessions() as db:
            answer = await health_modules._record_module_check_report(db, reader, checks=entries)
        return json.loads(answer)

    async def end(self, *, refusal: str | None = None, status: str = "completed") -> dict[str, Any]:
        """End the run and settle its cycle; the digest."""
        async with self.sessions() as db:
            if refusal is not None:
                await mac.note_refusal(db, self.run_id, refusal)
            run = await db.get(AssignmentRun, self.run_id)
            assert run is not None
            run.status, run.completed_at = status, datetime.now(UTC)
            run.stop_reason = mac.REFUSED_STOP_REASON if refusal is not None else None
            await db.commit()
            assert await cycles.settle_cycles(db) == 1
        async with self.sessions() as db:
            record = await db.get(HealthCycleRun, self.cycle_id)
            assert record is not None and record.digest is not None
            return record.digest

    async def report(self) -> HealthModuleCheckReport | None:
        async with self.sessions() as db:
            return await db.scalar(
                select(HealthModuleCheckReport).where(HealthModuleCheckReport.cycle_id == self.cycle_id)
            )

    async def finding(self, check: str) -> HealthCheckFinding | None:
        async with self.sessions() as db:
            return await db.scalar(
                select(HealthCheckFinding).where(
                    HealthCheckFinding.check_id == check_reports.agentic_check_id("opencti", check)
                )
            )


def _verdicts(report: HealthModuleCheckReport | None) -> dict[str, str]:
    assert report is not None
    return {entry["id"]: entry["verdict"] for entry in report.checks}


async def test_two_calls_in_one_cycle_merge_and_the_newest_verdict_wins() -> None:
    async with health_database() as sessions:
        round_ = await _Round(sessions).open()
        first = await round_.record((PLAYBOOK[0], "pass"), (PLAYBOOK[1], "fail"))
        opened = await round_.finding(PLAYBOOK[1])
        assert opened is not None and opened.status == STATUS_OPEN
        second = await round_.record((PLAYBOOK[1], "pass"), (PLAYBOOK[2], "warn"))
        report, resolved = await round_.report(), await round_.finding(PLAYBOOK[1])

    assert (first["created"], second["created"]) == (True, False)
    assert _verdicts(report) == {PLAYBOOK[0]: "pass", PLAYBOOK[1]: "pass", PLAYBOOK[2]: "warn"}
    assert report is not None and (report.passed, report.warned, report.failed, report.not_run) == (2, 1, 0, 0)
    assert second["not_reported"] == PLAYBOOK[3:]
    # The finding the first verdict opened is resolved by the later one, in the same cycle.
    assert resolved is not None and resolved.status == STATUS_RESOLVED


@pytest.mark.parametrize(("verdicts", "expected"), [(0, "incomplete"), (1, "incomplete"), (len(PLAYBOOK), "ok")])
async def test_the_run_of_a_round_the_budget_stops_is_ok_only_with_its_whole_report(
    verdicts: int, expected: str
) -> None:
    """#7330: a round stopped before its report was a success like any other."""
    async with health_database() as sessions:
        round_ = await _Round(sessions).open()
        if verdicts:
            await round_.record(*((check, "pass") for check in PLAYBOOK[:verdicts]))
        await round_.end(refusal=mab.REFUSED_CEILING_REACHED)
        async with sessions() as db:
            run = await db.get(AssignmentRun, round_.run_id)
            assert run is not None
            assert outcome_of(run) == expected


@pytest.mark.parametrize("code", [mab.REFUSED_CYCLE_CEILING_REACHED, mab.REFUSED_CEILING_REACHED])
async def test_a_round_its_ceiling_stops_keeps_its_verdicts_and_names_the_rest(code: str) -> None:
    async with health_database() as sessions:
        round_ = await _Round(sessions).open()
        await round_.record((PLAYBOOK[2], "fail"), (PLAYBOOK[0], "pass"))
        digest = await round_.end(refusal=code)
        report, finding = await round_.report(), await round_.finding(PLAYBOOK[2])

    assert report is not None
    assert [entry["id"] for entry in report.checks] == PLAYBOOK
    assert (report.passed, report.failed, report.not_run) == (1, 1, len(PLAYBOOK) - 2)
    added = [entry for entry in report.checks if entry["verdict"] == "not_run"]
    assert {entry[check_reports.STOPPED_BY_KEY] for entry in added} == {code}
    assert {entry["reason"] for entry in added} == {check_reports.STOPPED_REASONS[code]}
    assert finding is not None and finding.status == STATUS_OPEN
    assert digest["status"] == "budget_reached"
    assert (digest["check_report"]["recorded"], digest["check_report"]["not_run"]) == (True, len(PLAYBOOK) - 2)


async def test_a_round_stopped_before_its_first_verdict_stores_every_check_not_run() -> None:
    async with health_database() as sessions:
        round_ = await _Round(sessions).open()
        await round_.end(refusal=mab.REFUSED_CEILING_REACHED)
        report = await round_.report()
    assert _verdicts(report) == dict.fromkeys(PLAYBOOK, "not_run")


async def test_a_round_that_times_out_keeps_its_verdicts() -> None:
    async with health_database() as sessions:
        round_ = await _Round(sessions).open()
        await round_.record((PLAYBOOK[0], "warn"))
        digest = await round_.end(status="failed")
        report = await round_.report()
    assert report is not None and (report.warned, report.not_run) == (1, len(PLAYBOOK) - 1)
    assert {e.get(check_reports.STOPPED_BY_KEY) for e in report.checks[1:]} == {check_reports.STOPPED_ROUND_ENDED}
    assert digest["status"] == "failed"


async def test_a_round_that_ends_by_itself_with_checks_missing_reads_partial() -> None:
    async with health_database() as sessions:
        round_ = await _Round(sessions).open()
        await round_.record((PLAYBOOK[0], "pass"))
        digest = await round_.end()
    assert digest["status"] == "partial"
    assert {"what": "check_report", "reason": "incomplete"} in digest["skipped"]


async def test_a_check_list_that_cannot_be_read_adds_no_id(monkeypatch: pytest.MonkeyPatch) -> None:
    async with health_database() as sessions:
        round_ = await _Round(sessions).open()
        await round_.record((PLAYBOOK[0], "pass"))
        monkeypatch.setattr(check_reports, "module_playbook", lambda _module: "")
        digest = await round_.end(refusal=mab.REFUSED_CEILING_REACHED)
        report = await round_.report()
    assert _verdicts(report) == {PLAYBOOK[0]: "pass"}
    assert {"what": "check_report", "reason": "incomplete"} in digest["skipped"]


async def test_the_weekly_digest_counts_a_partial_round_once_and_only_when_closed() -> None:
    async with health_database() as sessions:
        round_ = await _Round(sessions).open()
        await round_.record((PLAYBOOK[0], "fail"), (PLAYBOOK[1], "pass"))

        async def _week() -> dict[str, Any]:
            now = datetime.now(UTC)
            async with sessions() as db:
                return await check_reports.weekly_module_summary(
                    db, since=now - timedelta(days=7), until=now + timedelta(minutes=1)
                )

        assert await _week() == {}
        await round_.end(refusal=mab.REFUSED_CEILING_REACHED)
        week = (await _week())["opencti"]
    assert (week["rounds"], week["passed"], week["failed"], week["not_run"]) == (1, 1, 1, len(PLAYBOOK) - 2)
    assert week["most_failed"] == [{"id": PLAYBOOK[0], "failed": 1, "warned": 0}]


async def _fleet(sessions: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[uuid.UUID, list[str]]:
    """The seeded fleet with one active OpenCTI registration; its id, and the triggers of the runs started."""
    started: list[str] = []

    async def _trigger(
        assignment: Any, agent: Any, payload: Any = None, db: Any = None, trigger_context: Any = None, **_kw: Any
    ) -> str:
        run = AssignmentRun(
            assignment_id=assignment.id, agent_id=agent.id, user_id=assignment.user_id, status="running"
        )
        db.add(run)
        await db.commit()
        started.append(payload["module_trigger"])
        return str(run.id)

    monkeypatch.setattr(assignment_engine, "trigger_assignment", _trigger)
    admin = make_user("admin", admin=True)
    registration_id = uuid.uuid4()
    async with sessions() as db:
        db.add(admin)
        await db.commit()
        await fleet_seed.seed_health_fleet(db)
        integration = Integration(id=uuid.uuid4(), provider="opencti", name="lab", user_id=admin.id)
        db.add(integration)
        await db.flush()
        db.add(
            PlatformRegistration(
                id=registration_id,
                platform_identifier="opencti",
                platform_url="https://cti.example.com",
                platform_title="OpenCTI",
                platform_version="7.0.0",
                status="active",
                integration_id=integration.id,
            )
        )
        await db.commit()
    await configure(sessions, admin, enabled=True)
    return registration_id, started


async def _pass(sessions: Any, now: datetime) -> int:
    async with sessions() as db:
        return await module_analyst.run_module_triggers(db, now=now)


async def test_a_round_with_no_room_for_one_call_is_not_started_and_stays_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with health_database() as sessions:
        _registration, started = await _fleet(sessions, monkeypatch)
        # The start reads the ledger at the real time: today's row, and tomorrow's for a run crossing midnight.
        today = datetime.now(UTC)
        periods = {mab.day_period(today), mab.day_period(today + timedelta(days=1))}
        async with sessions() as db:
            db.add_all([HealthModuleAnalystSpend(period=p, spent_cost_usd=Decimal(4)) for p in periods])
            await db.commit()
        assert await _pass(sessions, NOW) == 0
        async with sessions() as db:
            state = await db.scalar(
                select(HealthSignalState).where(HealthSignalState.kind == module_analyst.STATE_KIND)
            )
            assert state is not None
            # Refused, not taken: no cycle was left open and the round is still due.
            assert (state.refusal, state.fired_at) == (mab.REFUSED_CEILING_REACHED, None)
            assert await db.scalar(select(HealthCycle.id)) is None
            await db.execute(update(HealthModuleAnalystSpend).values(spent_cost_usd=Decimal(0)))
            await db.commit()
        assert await _pass(sessions, NOW + module_analyst.PASS_CADENCE) == 1
    assert started == ["round"]


async def test_a_round_a_ceiling_cut_waits_for_the_next_day(monkeypatch: pytest.MonkeyPatch) -> None:
    async with health_database() as sessions:
        registration_id, started = await _fleet(sessions, monkeypatch)
        assert await _pass(sessions, NOW) == 1
        async with sessions() as db:
            cycle = await db.scalar(select(HealthCycle).where(HealthCycle.target_id == registration_id))
            assert cycle is not None
            cycle.opened_at, cycle.closed_at = NOW, NOW + timedelta(minutes=5)
            cycle.status, cycle.stop_reason = "budget_reached", mab.REFUSED_CEILING_REACHED
            await db.flush()
            await check_reports.complete_report(db, cycle)
            # What the round found changes the finding set, which alone would start a change round.
            await check_reports.apply_verdicts(
                db,
                module="opencti",
                registration_id=registration_id,
                verdicts=[check_reports.CheckVerdict(check=PLAYBOOK[0], verdict="fail", recommendation="Fix it.")],
                now=NOW,
            )
            await db.commit()
        assert await _pass(sessions, NOW + timedelta(hours=6)) == 0
        assert await _pass(sessions, NOW + timedelta(days=1)) == 1
    assert started == ["round", "change"]
