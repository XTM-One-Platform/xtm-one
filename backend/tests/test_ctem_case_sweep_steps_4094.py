# SPDX-License-Identifier: Apache-2.0

"""#4094: no case sweep step is cancelled into the same overrun on every cycle.

* a step left ``running`` runs again last, marked ``running-again``; cancelled inside it once more, the
  next sweep skips it, completes the other steps and clears its cursor, and the sweep after runs it again;
* the ``retired`` and ``merge`` steps read the step's deadline (the ``declared`` step does since #4084);
* ``close_retired_asset_cases`` and ``merge_open_duplicates`` past their deadline read and fold nothing.

dev-docs/ctem-cases.md section 9bis.3 is the contract.
"""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_fold, duplicate_merge, first_measurement_merge
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import pending_events
from tests.test_ctem_pass_deadlines_4063 import _Db, _Redis, _steps

KEY = case_sweep.SWEEP_STEP_KEY.format(vertical="cyber")


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    return fake


async def test_a_stale_step_run_again_is_marked_running_again(monkeypatch: pytest.MonkeyPatch, redis: _Redis) -> None:
    declared = case_sweep.SWEEP_STEPS.index("declared")
    redis.kv[KEY] = f"{declared}:running"
    seen: list[Any] = []
    ran: list[str] = []
    _steps(monkeypatch, ran)
    from app.services.ctem.cases import case_drift_declared as drift

    async def cursor_while_declared(*_a: Any, **_k: Any) -> int:
        seen.append(redis.kv.get(KEY))
        ran.append("declared")
        return 0

    monkeypatch.setattr(drift, "close_declared_drift_cases", cursor_while_declared)
    await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=time.monotonic() + 60)  # type: ignore[arg-type]
    assert ran[-1] == "declared"
    assert seen == [f"{declared}:{case_sweep.STEP_RUNNING_AGAIN}"]


async def test_a_step_cancelled_twice_in_a_row_is_skipped_then_runs_again(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    declared = case_sweep.SWEEP_STEPS.index("declared")
    # The step was run again last and cancelled inside it once more.
    redis.kv[KEY] = f"{declared}:{case_sweep.STEP_RUNNING_AGAIN}"
    ran: list[str] = []
    _steps(monkeypatch, ran)
    counts = await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=time.monotonic() + 60)  # type: ignore[arg-type]
    assert "declared" not in ran
    assert counts["skipped_step"] == declared and counts["steps_done"] == len(case_sweep.SWEEP_STEPS) - 1
    assert "stopped_at_step" not in counts
    # The other steps completed: no cursor is left, so the next sweep runs every step, the skipped one too.
    assert KEY not in redis.kv
    ran.clear()
    counts = await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=time.monotonic() + 60)  # type: ignore[arg-type]
    assert "declared" in ran and "skipped_step" not in counts


async def test_a_step_cancelled_twice_is_never_the_last_step_of_the_next_sweep(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    for name in case_sweep.SWEEP_STEPS:
        index = case_sweep.SWEEP_STEPS.index(name)
        redis.kv[KEY] = f"{index}:{case_sweep.STEP_RUNNING_AGAIN}"
        order, stale, skipped = await case_sweep._sweep_order("cyber")
        assert skipped == index and stale is None
        assert index not in order and len(order) == len(case_sweep.SWEEP_STEPS) - 1


async def test_the_retired_and_merge_steps_read_the_step_deadline(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    from app.services.ctem.cases import case_asset_retire as retire

    seen: dict[str, list[Any]] = {"retired": [], "merge": [], "merge first": []}

    def record(name: str) -> Any:
        async def run(*_a: Any, deadline: float | None = None, **_k: Any) -> int:
            seen[name].append(deadline)
            return 0

        return run

    ran: list[str] = []
    _steps(monkeypatch, ran)
    monkeypatch.setattr(retire, "close_retired_asset_cases", record("retired"))
    monkeypatch.setattr(duplicate_merge, "merge_open_duplicates", record("merge"))
    monkeypatch.setattr(first_measurement_merge, "merge_first_measurement_cases", record("merge first"))
    deadline = time.monotonic() + 60
    await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=deadline)  # type: ignore[arg-type]
    assert seen == {"retired": [deadline], "merge": [deadline], "merge first": [deadline]}


async def test_close_retired_asset_cases_past_its_deadline_reads_no_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.ctem.cases import case_asset_retire as retire

    reads: list[object] = []

    async def heal(*_a: Any, **_k: Any) -> int:
        return 0

    async def retired(_db: object, org: object, _keys: object) -> dict[str, Any]:
        reads.append(org)
        return {}

    signal = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), subject_ref="host-1", case_id=uuid.uuid4())

    class _Session:
        async def execute(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [signal]), scalar_one=lambda: 1)

    monkeypatch.setattr(retire, "reopen_misretired_cases", heal)
    monkeypatch.setattr(retire, "_retired", retired)
    session = cast(AsyncSession, _Session())
    assert await retire.close_retired_asset_cases(session, deadline=time.monotonic() - 1) == 0
    assert reads == []


async def test_merge_open_duplicates_past_its_deadline_folds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_merge

    org = uuid.uuid4()
    cases = [SimpleNamespace(id=uuid.uuid4(), organization_id=org, keys=["k"]) for _ in range(2)]
    folded: list[object] = []

    async def merge(*_a: Any, **kw: Any) -> None:
        folded.append(kw)

    class _Session:
        async def execute(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))

    monkeypatch.setattr(case_fold, "duplicate_groups", lambda rows: [list(rows)])
    monkeypatch.setattr(case_merge, "merge_cases", merge)
    session = cast(AsyncSession, _Session())
    merged = await duplicate_merge.merge_open_duplicates(
        session, vertical="cyber", events=None, deadline=time.monotonic() - 1
    )
    assert merged == 0 and folded == []
