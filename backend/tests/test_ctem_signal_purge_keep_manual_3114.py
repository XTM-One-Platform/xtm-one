# SPDX-License-Identifier: Apache-2.0

"""#3114 on PostgreSQL: a purge with ``keep_manual`` keeps every case made by hand, whole, with the
signals it holds pointed at it, and counts truthfully; ``keep_manual`` false deletes it as before."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.user import User
from app.services import ctem_signal_purge as purge
from sqlalchemy import func, select
from tests.test_ctem_signal_purge_postgres import (NOW,  # noqa: F401
                                                   _database, _quiet, _signal,
                                                   _world)

pytestmark = pytest.mark.integration


async def _hand_made(session: Any, world: dict[str, Any]) -> dict[str, Any]:
    """A case a person split out of the automatic case ``opened``: two signals, one of them manual."""
    org = world["org"]
    hero = CtemCase(
        organization_id=org,
        title="Hero manual case",
        remediation_kind="manual",
        keys=[],
        state="remediating",
        owner_user_id=world["admin"],
        sla_due_at=NOW + timedelta(days=2),
    )
    session.add(hero)
    await session.flush()
    split = _signal(org, 90, id=uuid.uuid4(), state="case_opened", case_id=world["opened"])
    split.source_provider = "defender"
    split.recorded_via = "tool"
    split.recorded_by = "agent"
    typed = _signal(org, 91, id=uuid.uuid4(), state="case_opened", case_id=hero.id)
    typed.source_provider = "manual"
    typed.recorded_via = "tool"
    typed.recorded_by = "agent"
    session.add_all([split, typed])
    await session.flush()
    session.add_all(
        [
            CtemCaseEvent(case_id=hero.id, actor="a person", kind="created", to_value="manual", reason="demo"),
            CtemCaseEvent(case_id=hero.id, actor="system", kind="signal", issue=f"signal:{typed.id}"),
            CtemCaseIssue(case_id=hero.id, source="signal", external_id=str(split.id)),
            CtemCaseIssue(case_id=hero.id, source="signal", external_id=str(typed.id)),
        ]
    )
    await session.commit()
    return {"hero": hero.id, "split": split.id, "typed": typed.id}


async def _run(sessions: Any, session: Any, world: dict[str, Any], *, keep_manual: bool) -> dict[str, Any]:
    admin = await session.get(User, world["admin"])
    status = purge.new_status(str(uuid.uuid4()), admin, resync=False, keep_manual=keep_manual)
    done = await purge.run_job(status, world["admin"], sessions=sessions)
    assert done["state"] == "done", done["error"]
    session.expire_all()
    return done


async def test_the_counts_leave_out_the_hand_made_case_and_its_signals() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        await _hand_made(session, world)
        assert await purge.counts(session) == {"signals": 3, "cases": 2}
        assert await purge.counts(session, keep_manual=False) == {"signals": 5, "cases": 3}


async def test_keep_manual_keeps_the_hand_made_case_whole_with_its_signals() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        hero = await _hand_made(session, world)
        done = await _run(sessions, session, world, keep_manual=True)
        counts = done["steps"]["purge"]["counts"]
        assert counts["cases"] == 2 and counts["signals"] == 3
        assert counts["manual_cases_kept"] == 1 and counts["manual_case_signals_kept"] == 2
        assert "manual_kept" not in counts  # the hand-made case's signals are kept in place, never snapshotted
        assert done["steps"]["purge"]["kept_case_ids"] == [str(hero["hero"])]
        case = await session.get(CtemCase, hero["hero"])
        assert case is not None and case.state == "remediating" and case.owner_user_id == world["admin"]
        assert case.sla_due_at is not None
        assert {c.id for c in (await session.execute(select(CtemCase))).scalars()} == {world["legacy"], hero["hero"]}
        members = {
            i.external_id
            for i in (
                await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == hero["hero"]))
            ).scalars()
        }
        assert members == {str(hero["split"]), str(hero["typed"])}
        events = await session.scalar(
            select(func.count()).select_from(CtemCaseEvent).where(CtemCaseEvent.case_id == hero["hero"])
        )
        assert events == 2
        # Both signals stay, pointed at the case that holds them; the automatic case they came from is gone.
        rows = {s.id: s for s in (await session.execute(select(CtemSignal))).scalars()}
        assert set(rows) == {hero["split"], hero["typed"]}
        assert all(s.case_id == hero["hero"] and s.state == "case_opened" for s in rows.values())


async def test_keep_manual_false_deletes_the_hand_made_case_as_before() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        hero = await _hand_made(session, world)
        # The manual signal is dropped (no snapshot), so no Redis is needed.
        done = await _run(sessions, session, world, keep_manual=False)
        counts = done["steps"]["purge"]["counts"]
        assert counts["cases"] == 3 and counts["signals"] == 5
        assert "manual_cases_kept" not in counts and "kept_case_ids" not in done["steps"]["purge"]
        assert await session.get(CtemCase, hero["hero"]) is None
        assert await session.scalar(select(func.count()).select_from(CtemSignal)) == 0
