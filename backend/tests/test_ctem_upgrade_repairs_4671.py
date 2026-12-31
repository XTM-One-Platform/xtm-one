# SPDX-License-Identifier: Apache-2.0

"""#4671: the CTEM upgrade steps run in the worker, one after the other.

* the worker runs every step once, in order;
* one step that raises never stops the next;
* a web process runs them only when no worker holds the background work after its grace;
* the web lifespan starts one task for them, never one task per step.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from app.services import background_role
from app.services.ctem.repairs import (
    finding_address_backfill,
    finding_kind_correction,
    merged_gate_backfill,
    reopened_issue_backfill,
    reopened_proof_backfill,
    signal_routes_upgrade,
    silent_reopening_undo,
)
from app.services.ctem.repairs import upgrade_repairs as repairs

STEPS = ["first", "second", "third"]


def _fake_repairs(monkeypatch: Any, calls: list[str], *, failing: str | None = None) -> None:
    def make(name: str) -> Any:
        async def run() -> dict[str, int]:
            calls.append(name)
            if name == failing:
                raise RuntimeError("boom")
            return {}

        return run

    monkeypatch.setattr(repairs, "_repairs", lambda: [(name, make(name)) for name in STEPS])


def test_the_steps_of_this_release() -> None:
    """#7232: the repairs release 1.261228.1 runs are gone; the first step also serves a new organization."""
    assert repairs._repairs() == [
        ("ctem-signal-routes-upgrade", signal_routes_upgrade.run_upgrade_repair),
        ("ctem-reopened-proof-backfill", reopened_proof_backfill.run_repair),
        ("ctem-merged-gate-backfill", merged_gate_backfill.run_repair),
        ("ctem-silent-reopening-undo", silent_reopening_undo.run_repair),
        ("ctem-reopened-issue-backfill", reopened_issue_backfill.run_repair),
        ("ctem-finding-address-backfill", finding_address_backfill.run_repair),
        ("ctem-finding-kind-correction", finding_kind_correction.run_repair),
    ]


async def test_the_worker_runs_every_repair_in_order(monkeypatch: Any) -> None:
    calls: list[str] = []
    _fake_repairs(monkeypatch, calls)
    assert await repairs.run_in_worker() == 3
    assert calls == STEPS


async def test_a_failing_repair_never_stops_the_next(monkeypatch: Any) -> None:
    calls: list[str] = []
    _fake_repairs(monkeypatch, calls, failing="second")
    assert await repairs.run_in_worker() == 2
    assert calls == STEPS


@pytest.mark.parametrize(("worker_alive", "expected"), [(True, 0), (False, 3)])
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
    assert "signal_routes_upgrade" not in source


def test_the_worker_loops_run_the_repairs() -> None:
    assert "_upgrade_repairs_once()" in inspect.getsource(background_role.run_worker_loops)
