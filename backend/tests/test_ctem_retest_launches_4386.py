"""One launch approval per scenario and asset for the detection desk's re-tests (#4386)."""

from __future__ import annotations

import inspect
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.openaev_detection_desk import LAUNCH_PREFIX
from app.services.ctem.validation import retest_launches as launches

NOW = datetime(2026, 12, 8, 22, 0, tzinfo=UTC)
KEY = f"{LAUNCH_PREFIX}scenario-s:asset-h"


def _ask() -> dict[str, Any]:
    return {
        "question": "Re-run scenario S on host H to re-test the gap?",
        "context": "The remediation was answered done.",
        "options": [{"key": "approve", "label": "Approve"}, {"key": "reject", "label": "Reject"}],
        "recommendation": "approve",
    }


def test_the_key_names_scenario_and_asset() -> None:
    assert launches.scenario_asset_of(KEY) == ("scenario-s", "asset-h")
    # A weekly plan launch keyed by the scenario alone is left as it is.
    assert launches.scenario_asset_of(f"{LAUNCH_PREFIX}scenario-s") is None
    assert launches.scenario_asset_of("openaev:detection-desk:retest:x:y") is None
    assert launches.scenario_asset_of(f"{LAUNCH_PREFIX}s:h:extra") is None
    assert launches.scenario_asset_of(None) is None


def test_the_payload_merge_keeps_order_and_drops_duplicates() -> None:
    kept = {"simulation_id": "sim", "retest_ids": ["r1"], "gap_keys": ["g1"]}
    merged = launches.merged_payload(kept, {"retest_id": "r2", "gap_keys": ["g1", "g2"]})
    assert merged == {"simulation_id": "sim", "retest_ids": ["r1", "r2"], "gap_keys": ["g1", "g2"]}
    assert launches.merged_payload(merged, {"retest_ids": ["r2"]}) == merged


def test_the_card_says_how_many_gaps_one_run_re_tests() -> None:
    once = launches.with_count(_ask(), 3)
    assert once is not None and once["context"].endswith("One run re-tests 3 gaps.")
    again = launches.with_count(once, 4)
    assert again is not None and again["context"].count("One run re-tests") == 1
    assert again["context"].endswith("One run re-tests 4 gaps.")
    assert len(again["context"]) <= 800
    assert launches.with_count(None, 2) is None


def test_the_write_path_joins_before_any_new_card() -> None:
    """``create_work_item`` asks the join before it writes a needs_human item, and answers the joined one."""
    from app.services import work_item

    source = inspect.getsource(work_item.create_work_item)
    assert "ctem_retest_launches.join_open_launch(" in source
    assert source.index("join_open_launch(") < source.index("item = WorkItem(")
    assert '"dedupe_by": "retest_launch"' in source
    # The generic key dedupe runs first: a launch approval must not be returned there unchanged.
    assert "not ctem_retest_launches.skips_generic_dedupe(key, needs_human)" in source
    assert source.index("skips_generic_dedupe(") < source.index("_same_open_item(")


def test_a_launch_approval_filed_with_dedupe_skips_the_generic_dedupe() -> None:
    assert launches.skips_generic_dedupe(KEY, True)
    # Without a person to ask, or on any other key, the generic dedupe stands.
    assert not launches.skips_generic_dedupe(KEY, None)
    assert not launches.skips_generic_dedupe(f"{LAUNCH_PREFIX}scenario-only", True)
    assert not launches.skips_generic_dedupe("dev:other", True)
    assert not launches.skips_generic_dedupe(None, True)


def test_the_case_sweep_folds_old_duplicates() -> None:
    from app.services.ctem.scheduling import background_passes as ctem_background_passes

    assert "ctem_retest_launches.fold_open_launches(db)" in inspect.getsource(ctem_background_passes._case_sweep)


# --- PostgreSQL: the acceptance test of #4386 ---------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemretestlaunch", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: Any) -> dict[str, Any]:
    import app.models  # noqa: F401 - registers every mapper on Base.metadata
    from app.models.agent import Agent
    from app.models.user import User

    admin = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Admin",
        hashed_password="x",
        role="admin",
    )
    session.add(admin)
    await session.flush()
    agent = Agent(id=uuid.uuid4(), name="Detection desk", user_id=admin.id)
    session.add(agent)
    await session.commit()
    return {"user": admin.id, "agent": agent.id}


def _launch(world: dict[str, Any], n: int, *, at: datetime, status: str = "blocked") -> Any:
    from app.models.work_item import WorkItem

    return WorkItem(
        user_id=world["user"],
        owner_agent_id=world["agent"],
        title=f"Re-test gap {n} on host H",
        description=f"Re-test of gap {n}.",
        correlation_key=KEY,
        status=status,
        needs_human=True if status == "blocked" else None,
        waits_for_user_id=world["user"],
        ask=_ask(),
        payload={"simulation_id": "sim", "retest_ids": [f"r{n}"], "gap_keys": [f"g{n}"]},
        created_at=at,
        last_activity_at=at,
    )


async def _join(session: Any, world: dict[str, Any], n: int) -> Any:
    joined = await launches.join_open_launch(
        session,
        correlation_key=KEY,
        user_id=world["user"],
        owner_agent_id=world["agent"],
        workspace_id=None,
        title=f"Re-test gap {n} on host H",
        payload={"retest_id": f"r{n}", "gap_key": f"g{n}"},
        now=NOW,
    )
    await session.commit()
    return joined


@pytest.mark.integration
async def test_three_gaps_answered_done_ask_one_launch_and_a_later_gap_asks_again() -> None:
    from app.models.work_item import WorkItem

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        # Gap 1 finds no approval waiting: the caller files it.
        assert await _join(session, world, 1) is None
        first = _launch(world, 1, at=NOW)
        session.add(first)
        await session.commit()
        # Gaps 2 and 3, answered done minutes later, join it: no second card.
        assert (await _join(session, world, 2)).id == first.id
        assert (await _join(session, world, 3)).id == first.id
        session.expire_all()
        rows = (await session.execute(select(WorkItem).where(WorkItem.correlation_key == KEY))).scalars().all()
        assert len(rows) == 1
        kept = rows[0]
        assert kept.payload["retest_ids"] == ["r1", "r2", "r3"]
        assert kept.payload["gap_keys"] == ["g1", "g2", "g3"]
        assert kept.ask["context"].endswith("One run re-tests 3 gaps.")
        assert "Also re-tests: Re-test gap 3 on host H" in kept.description
        # The person answers it: a fourth gap answered after that files a new approval.
        kept.status, kept.needs_human = "done", None
        await session.commit()
        assert await _join(session, world, 4) is None


@pytest.mark.integration
async def test_pre_existing_duplicates_fold_into_the_oldest() -> None:
    from app.models.work_item import WorkItem

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        items = [_launch(world, n, at=NOW + timedelta(minutes=n)) for n in (1, 2, 3)]
        session.add_all(items)
        await session.commit()
        assert await launches.fold_open_launches(session, now=NOW) == 2
        await session.commit()
        assert await launches.fold_open_launches(session, now=NOW) == 0  # idempotent
        session.expire_all()
        rows = (
            (
                await session.execute(
                    select(WorkItem).where(WorkItem.correlation_key == KEY).order_by(WorkItem.created_at)
                )
            )
            .scalars()
            .all()
        )
        keeper, *folded = rows
        assert keeper.status == "blocked" and keeper.needs_human is True
        assert keeper.payload["retest_ids"] == ["r1", "r2", "r3"]
        for item in folded:
            assert item.status == "cancelled" and not item.needs_human
            assert str(keeper.id) in item.result
