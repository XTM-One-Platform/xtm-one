"""A seeded assignment that replaces others keeps their row, switch and runs (#6825).

``seed_builtin_assignments`` against real PostgreSQL, on the rows the OpenCRQ risk
desk had before its three register assignments became one.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents import opencrq_risk_budget_desk as desk
from app.agents.seed import seed_builtin_assignments
from app.integrations.poll_adapters import opencrq as opencrq_polls
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.builtin_override import BuiltinAssignmentOverride
from app.models.user import User
from app.services import opencrq_job_events
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PRICED, SCORED, INGESTED = desk.REGISTER_REFRESH_WAS
_T0 = datetime(2026, 12, 27, 8, 0, tzinfo=UTC)
#: What each replaced assignment listened to.
_EVENTS = {
    PRICED: "risk_scenario_recomputed",
    SCORED: "finding_score_changed",
    INGESTED: "control_validation_ingested",
}


class _Redis:
    """The string and sorted-set commands the poll position uses."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(self, key: str, value: Any, ex: int | None = None) -> None:
        self.values[key] = value

    async def zrange(self, key: str, _start: int, _end: int, withscores: bool = False) -> list[Any]:
        assert withscores
        return list(self.values.get(key, {}).items())

    async def zadd(self, key: str, members: dict[str, float], nx: bool = False) -> None:
        self.values[key] = {**members, **self.values.get(key, {})}

    async def zscore(self, key: str, member: str) -> float | None:
        score: float | None = self.values.get(key, {}).get(member)
        return score

    async def expire(self, _key: str, _seconds: int) -> None:
        return None

    def polled(self, row: Assignment, cursor: str, *seen: str) -> None:
        self.values[f"event_cursor:{row.id}"] = cursor
        self.values[f"event_seen:{row.id}"] = {f"opencrq:t1:{run}": 1.0 for run in seen}


@pytest.fixture
def _redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    redis = _Redis()

    async def _client() -> _Redis:
        return redis

    monkeypatch.setattr("app.core.redis.redis_client", _client)
    monkeypatch.setattr("app.agents.seed.BUILTIN_ASSIGNMENTS", desk.RISK_BUDGET_DESK_ASSIGNMENTS)
    return redis


async def _old_desk(db: Any, **switches: dict[str, Any]) -> tuple[dict[str, Assignment], uuid.UUID]:
    """The desk before the upgrade: the three rows, each with *switches* laid over "off"."""
    async with db.sessions() as session:
        user = User(id=uuid.uuid4(), email="risk@test.local", full_name="Risk", hashed_password="x")
        session.add(user)
        await session.flush()
        agent = Agent(
            id=uuid.uuid4(), name="Risk Desk", slug=desk.ORCHESTRATOR, is_builtin=True, is_company_managed=True
        )
        session.add(agent)
        await session.flush()
        rows = {}
        for index, (name, key) in enumerate(((PRICED, "priced"), (SCORED, "scored"), (INGESTED, "ingested"))):
            on = {"enabled": False, "paused_reason": "created_disabled", **switches.get(key, {})}
            if on["enabled"]:
                on = {**on, "paused_reason": None, "run_as_user_id": user.id}
            rows[name] = Assignment(
                id=uuid.uuid4(),
                agent_id=agent.id,
                name=name,
                prompt="old",
                is_company_managed=True,
                trigger_type="integration_event",
                trigger_config={"provider": "opencrq", "event": _EVENTS[name], "max_concurrent_runs": 1},
                created_at=_T0 + timedelta(seconds=index),
                execution_count=index + 1,
                **on,
            )
            session.add(rows[name])
        await session.commit()
        return rows, user.id


async def _add_run(db: Any, row: Assignment, status: str) -> uuid.UUID:
    async with db.sessions() as session:
        run = AssignmentRun(id=uuid.uuid4(), assignment_id=row.id, agent_id=row.agent_id, status=status)
        session.add(run)
        await session.commit()
        return run.id


async def _boot(db: Any) -> dict[str, Assignment]:
    """One boot's seed; the register assignments after it, by name."""
    async with db.sessions() as session:
        await seed_builtin_assignments(session, platform_mode="xtm_one")
    async with db.sessions() as session:
        names = (desk.REGISTER_REFRESH, *desk.REGISTER_REFRESH_WAS)
        rows = list((await session.execute(select(Assignment).where(Assignment.name.in_(names)))).scalars())
    assert len({row.name for row in rows}) == len(rows)
    return {row.name: row for row in rows}


async def _run_rows(db: Any) -> dict[uuid.UUID, uuid.UUID | None]:
    async with db.sessions() as session:
        return dict((await session.execute(select(AssignmentRun.id, AssignmentRun.assignment_id))).tuples().all())


_ON = {"enabled": True}


async def test_the_three_on_become_one_with_their_runs_and_a_second_boot_changes_nothing(_redis: _Redis) -> None:
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        old, user_id = await _old_desk(db, priced=_ON, scored=_ON, ingested=_ON)
        runs = [await _add_run(db, row, status) for row in old.values() for status in ("completed", "queued")]

        after = await _boot(db)
        assert list(after) == [desk.REGISTER_REFRESH]
        row = after[desk.REGISTER_REFRESH]
        assert row.id == old[PRICED].id
        assert row.enabled and row.run_as_user_id == user_id
        assert row.trigger_config["event"] == opencrq_job_events.RISK_REGISTER_CHANGED
        assert row.trigger_config["max_concurrent_runs"] == 1
        assert row.execution_count == 6
        assert await _run_rows(db) == dict.fromkeys(runs, row.id), "no run is deleted"

        again = (await _boot(db))[desk.REGISTER_REFRESH]
        assert (again.id, again.enabled, again.run_as_user_id) == (row.id, True, user_id)
        assert again.execution_count == 6
        assert await _run_rows(db) == dict.fromkeys(runs, row.id)


@pytest.mark.parametrize(
    ("on", "kept"),
    [(("ingested",), INGESTED), (("scored", "ingested"), SCORED), ((), PRICED)],
)
async def test_the_desk_stays_on_when_any_of_the_three_was_on(_redis: _Redis, on: tuple[str, ...], kept: str) -> None:
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        old, user_id = await _old_desk(db, **dict.fromkeys(on, _ON))
        after = await _boot(db)
        assert list(after) == [desk.REGISTER_REFRESH]
        row = after[desk.REGISTER_REFRESH]
        assert row.id == old[kept].id
        assert row.enabled is bool(on)
        assert row.run_as_user_id == (user_id if on else None)


async def test_an_emergency_stop_in_effect_stays(_redis: _Redis) -> None:
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        old, _ = await _old_desk(db, priced=_ON, scored={"paused_reason": "panic_stop"})
        row = (await _boot(db))[desk.REGISTER_REFRESH]
        assert row.id == old[SCORED].id
        assert not row.enabled and row.paused_reason == "panic_stop", "the stop's resume switches it on again"


async def test_a_fleet_pause_is_kept_over_a_row_nobody_switched_on(_redis: _Redis) -> None:
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        old, _ = await _old_desk(db, ingested={"paused_reason": "fleet_pause"})
        row = (await _boot(db))[desk.REGISTER_REFRESH]
        assert (row.id, row.enabled, row.paused_reason) == (old[INGESTED].id, False, "fleet_pause")


async def test_a_run_in_progress_keeps_its_assignment_until_it_ends(_redis: _Redis) -> None:
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        old, _ = await _old_desk(db, priced=_ON, scored=_ON, ingested=_ON)
        # Two run at once: the row of one is kept, the other's waits for its run.
        first, second = [await _add_run(db, old[name], "running") for name in (SCORED, INGESTED)]
        waiting = await _add_run(db, old[INGESTED], "delayed")

        after = await _boot(db)
        assert set(after) == {desk.REGISTER_REFRESH, INGESTED}
        row = after[desk.REGISTER_REFRESH]
        assert row.id == old[SCORED].id
        assert await _run_rows(db) == {first: row.id, second: old[INGESTED].id, waiting: row.id}
        # Resumed by another worker, the run finds its assignment on; no event reaches it.
        assert after[INGESTED].enabled and after[INGESTED].trigger_type == "manual"
        assert set(await _boot(db)) == {desk.REGISTER_REFRESH, INGESTED}, "still running at the next boot"

        async with db.sessions() as session:
            run = await session.get(AssignmentRun, second)
            run.status = "completed"
            await session.commit()
        after = await _boot(db)
        assert list(after) == [desk.REGISTER_REFRESH]
        assert after[desk.REGISTER_REFRESH].execution_count == 6
        assert await _run_rows(db) == dict.fromkeys((first, second, waiting), row.id)


async def test_a_job_that_finished_during_the_upgrade_is_read_once(
    _redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its assignment had not polled it, and the kept one's own cursor is already past it."""
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        old, _ = await _old_desk(db, priced=_ON, scored=_ON)
        _redis.polled(old[PRICED], "2026-12-27T08:05:00Z", "price")
        _redis.polled(old[SCORED], "2026-12-27T08:01:00Z", "score")
        # Never on: what it last read is no reason to read the past again.
        _redis.polled(old[INGESTED], "2026-10-01T00:00:00Z")
        row = (await _boot(db))[desk.REGISTER_REFRESH]

        finished = {"score": "08:01", "missed": "08:03", "price": "08:05"}

        async def _list(_credential: str, event: str, since: str, *, tenant_id: str = "", limit: int) -> Any:
            assert event == opencrq_job_events.RISK_REGISTER_CHANGED
            assert since == "2026-12-27T08:01:00Z"
            runs = [
                {"id": name, "kind": "finding-score-recompute", "finishedAt": f"2026-12-27T{at}:00Z"}
                for name, at in finished.items()
            ]
            return runs, "https://crq", "t1", None

        monkeypatch.setattr(opencrq_job_events, "list_finished_runs", _list)
        (event,) = await opencrq_polls._poll_opencrq_job_runs(
            "https://crq||tok",
            opencrq_job_events.RISK_REGISTER_CHANGED,
            row,
            _redis,  # type: ignore[arg-type]
        )
        assert [c["id"] for c in event["covers"]] == ["missed"]


async def test_a_redis_failure_never_blocks_the_boot(_redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(_key: str) -> None:
        raise ConnectionError("redis is down")

    monkeypatch.setattr(_redis, "get", _down)
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        await _old_desk(db, priced=_ON, scored=_ON)
        assert (await _boot(db))[desk.REGISTER_REFRESH].enabled


async def test_the_operator_settings_of_the_kept_row_follow_its_name(_redis: _Redis) -> None:
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        await _old_desk(db, scored=_ON)
        async with db.sessions() as session:
            for name, timeout in ((PRICED, 100), (SCORED, 200)):
                session.add(
                    BuiltinAssignmentOverride(
                        agent_slug=desk.ORCHESTRATOR, assignment_name=name, overrides={"timeout_seconds": timeout}
                    )
                )
            await session.commit()
        await _boot(db)
        async with db.sessions() as session:
            stored = (await session.execute(select(BuiltinAssignmentOverride))).scalars()
            assert {o.assignment_name: o.overrides["timeout_seconds"] for o in stored} == {
                PRICED: 100,
                desk.REGISTER_REFRESH: 200,
            }


async def test_a_fresh_install_and_an_operators_own_assignment_are_untouched(_redis: _Redis) -> None:
    async with scratch_database("renames", tables=ALL_TABLES, extensions=("vector",)) as db:
        old, _ = await _old_desk(db, scored=_ON)
        async with db.sessions() as session:
            for row in old.values():
                mine = await session.get(Assignment, row.id)
                mine.operator_added = True
            await session.commit()
        after = await _boot(db)
        assert set(after) == {desk.REGISTER_REFRESH, *desk.REGISTER_REFRESH_WAS}
        assert not after[desk.REGISTER_REFRESH].enabled, "a new install starts off"
        assert after[SCORED].enabled and after[SCORED].trigger_config["event"] == "finding_score_changed"
