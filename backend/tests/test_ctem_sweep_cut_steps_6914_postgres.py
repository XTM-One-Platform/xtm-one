# SPDX-License-Identifier: Apache-2.0

"""#6914 on PostgreSQL: more cases than one deadline allows are all read over the next sweeps, the last one included."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_unaffected_close as unaffected
from app.services.ctem.core import batched_reads
from app.services.ctem.core import deadline as ctem_deadline
from app.services.ctem.core import sweep_round as rounds
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import pending_events
from tests import test_ctem_accepted_risk_fixed_6841_postgres as accepted
from tests.test_ctem_case_asset_retire import NOW, _case_on, _database, _org, _record
from tests.test_ctem_pass_deadlines_4063 import _Redis
from tests.test_ctem_pass_deadlines_4063 import redis as redis

pytestmark = pytest.mark.integration

world = accepted.world
risk = accepted.risk
CURSOR = case_sweep.SWEEP_STEP_KEY.format(vertical="cyber")
PLACE = rounds.PLACE_KEY.format(vertical="cyber", step="retired")
RETIRED = case_sweep.SWEEP_STEPS.index("retired")


class _Clock:
    """A deadline that passes after *checks* reads of the clock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, checks: int) -> None:
        self.checks, self.left = checks, checks
        monkeypatch.setattr(ctem_deadline, "past_deadline", self.past)

    def past(self, deadline: float | None) -> bool:
        if deadline is None:
            return False
        self.left -= 1
        return self.left < 0


async def _retired_step(world: Any, clock: _Clock, redis: _Redis, days: float, *, cancelled: bool = False) -> None:
    """One sweep that has time for the retired step only."""
    clock.left = clock.checks
    redis.kv[CURSOR] = f"{RETIRED}:next"
    async with world.sessions() as session:
        if cancelled:

            async def commit() -> None:
                raise asyncio.CancelledError

            session.commit = commit
        await case_sweep.sweep(
            session,
            events=pending_events.PendingEvents(),
            now=accepted._at(days),
            deadline=time.monotonic() - 1,
            min_steps=1,
        )


async def _open_cases(risk: Any, *ids: int) -> None:
    """Open patch cases on hosts the inventory does not hold: read at each round, they stay open."""
    for n in ids:
        other = accepted._Risk(risk.world)
        await other.accept(
            (f"open-{n}", f"host-{n}", f"CVE-2026-{70000 + n}"),
            id=uuid.UUID(int=n), state="new", accepted_until=None, accepted_reason=None,
        )  # fmt: skip


async def test_every_case_is_read_and_the_accepted_one_resolves_over_the_sweeps(
    risk: Any, redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    await risk.accept(("f1", "srv-a"), id=uuid.UUID(int=3))
    await risk.as_before()
    await _open_cases(risk, 1, 2, 4, 5, 6)
    read: list[int] = []
    settle = unaffected._settle_case

    async def recorded(db: Any, case: CtemCase, **values: Any) -> bool:
        read.append(case.id.int)
        if case.id.int == 2:
            raise RuntimeError("the close of this case fails")
        return await settle(db, case, **values)

    monkeypatch.setattr(unaffected, "_settle_case", recorded)
    # #7486: a batch of one case is read on its own, so three reads of the clock are three cases.
    monkeypatch.setattr(batched_reads, "CASES", 1)
    clock = _Clock(monkeypatch, checks=3)
    places: list[str] = []
    for _ in range(12):
        await _retired_step(risk.world, clock, redis, 2)
        places.append(redis.kv.get(PLACE, ""))
        if places[-1] == "3:":
            break
    # Each case once and in order, the one that failed too, up to the highest id.
    assert read == [1, 2, 3, 4, 5, 6]
    assert places[-1] == "3:" and len(places) > 2 and len(set(places)) == len(places)
    assert await risk.state() == accepted.DONE


async def test_a_step_rolled_back_before_its_commit_closes_its_case_at_the_next_sweep(
    risk: Any, redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    await risk.accept(("f1", "srv-a"), id=uuid.UUID(int=3))
    await risk.as_before()
    redis.kv[PLACE] = "2:"
    clock = _Clock(monkeypatch, checks=50)
    with pytest.raises(asyncio.CancelledError):
        await _retired_step(risk.world, clock, redis, 2, cancelled=True)
    assert redis.kv[PLACE] == "2:" and await risk.state() == accepted.OPEN
    await _retired_step(risk.world, clock, redis, 2)
    assert await risk.state() == accepted.DONE


async def test_a_retired_close_cut_at_every_case_still_reaches_the_last(monkeypatch: pytest.MonkeyPatch) -> None:
    """The inventory read alone takes the whole deadline: each pass still closes one case and goes on after it."""
    monkeypatch.setattr(retire, "PASS_BATCH", 2)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            for n in range(4):
                session.add(_record(org, f"FiligranHQ/old-{n}", "inactive", f"old-{n}", tags=["archived"]))
                case, first = await _case_on(session, org, f"FiligranHQ/old-{n}")
                # More signals than a batch: the case is settled on all of them.
                for _ in range(2):
                    values = {
                        c.key: getattr(first, c.key)
                        for c in CtemSignal.__table__.columns
                        if c.key not in ("id", "dedupe_key", "created_at", "updated_at")
                    }
                    more = CtemSignal(**values, dedupe_key=f"d-{uuid.uuid4().hex}")
                    session.add(more)
                    await session.flush()
                    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(more.id), open=True))
            await session.commit()
        clock = _Clock(monkeypatch, checks=1)
        run = rounds.PassRun()
        resolved: list[int] = []
        for _ in range(8):
            clock.left, run.cut = clock.checks, False
            async with sessions() as session:
                resolved.append(await retire.close_retired_asset_cases(session, now=NOW, deadline=1.0, run=run))
                await session.commit()
            if not run.cut:
                break
        assert not run.cut and sum(resolved) == 4 and max(resolved) == 1
