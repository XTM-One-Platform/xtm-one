# SPDX-License-Identifier: Apache-2.0

"""#4671: the CTEM one-off upgrade repairs run in the worker, one after the other.

* the worker runs every repair once, in order, the vulnerability backfill last;
* one repair that raises never stops the next;
* a web process runs them only when no worker holds the background work after its grace;
* the web lifespan starts one task for them, never one task per repair.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from app.services import background_role
from app.services.ctem.repairs import upgrade_repairs as repairs


def _fake_repairs(monkeypatch: Any, calls: list[str], *, failing: str | None = None) -> None:
    names = [name for name, _ in repairs._repairs()]

    def make(name: str) -> Any:
        async def run() -> dict[str, int]:
            calls.append(name)
            if name == failing:
                raise RuntimeError("boom")
            return {}

        return run

    monkeypatch.setattr(repairs, "_repairs", lambda: [(name, make(name)) for name in names])


def test_every_repair_is_listed_once_with_the_backfill_last() -> None:
    names = [name for name, _ in repairs._repairs()]
    assert len(names) == len(set(names)) == 40
    assert names.index("ctem-device-case-fold-repair") < names.index("ctem-case-decision-fold")
    assert names.index("ctem-pir-desk-case-fold") < names.index("ctem-case-decision-fold")
    assert "ctem-cross-case-cancel-repair" in names
    assert names[-3:] == ["ctem-side-finding-backfill", "ctem-threat-reach-backfill", "ctem-vulnerability-backfill"]
    assert all(callable(run) for _, run in repairs._repairs())


async def test_the_worker_runs_every_repair_in_order(monkeypatch: Any) -> None:
    calls: list[str] = []
    _fake_repairs(monkeypatch, calls)
    assert await repairs.run_in_worker() == 40
    assert calls == [name for name, _ in repairs._repairs()]


async def test_a_failing_repair_never_stops_the_next(monkeypatch: Any) -> None:
    calls: list[str] = []
    _fake_repairs(monkeypatch, calls, failing="ctem-past-due-repair")
    assert await repairs.run_in_worker() == 39
    assert len(calls) == 40


@pytest.mark.parametrize(("worker_alive", "expected"), [(True, 0), (False, 40)])
async def test_a_web_process_runs_them_only_without_a_worker(
    monkeypatch: Any, worker_alive: bool, expected: int
) -> None:
    calls: list[str] = []
    _fake_repairs(monkeypatch, calls)

    async def web_runs() -> bool:
        return not worker_alive

    monkeypatch.setattr(background_role, "web_runs_background_work", web_runs)
    assert await repairs.run_in_web(grace_seconds=0) == expected
    assert len(calls) == expected


def test_the_web_grace_outlasts_a_worker_heartbeat() -> None:
    assert repairs.WEB_GRACE_SECONDS >= 3 * background_role.HEARTBEAT_EVERY_SECONDS


def test_the_web_lifespan_starts_one_task_for_the_repairs() -> None:
    from app import main

    source = inspect.getsource(main._do_all_startup_work)
    assert "run_in_web as run_ctem_upgrade_repairs" in source
    for name in ("run_vulnerability_backfill", "run_family_key", "ctem-vulnerability-backfill"):
        assert name not in source, name


def test_the_worker_loops_run_the_repairs() -> None:
    assert "_upgrade_repairs_once()" in inspect.getsource(background_role.run_worker_loops)
