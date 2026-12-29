# SPDX-License-Identifier: Apache-2.0

"""A per-row read that meets a dead session stops the batch; the attack surface scan runs past the cycle budget.

1. ``PendingRollbackError`` (the connection invalidated mid-pass, a worker rollout) was swallowed by each per-row
   read handler of ``ctem_scope_gate_store``: every next row reused the dead session, logged the same failure and
   was recorded as a failed read. It is now raised to the pass, which releases its session; any other read error
   is still the row's own (its decision input unchanged).
2. The external attack surface scan ran inside the 20 s cycle budget and was cancelled at 30 s on every try, so no
   scan completed. It now runs in its own task under its own limit, one at a time.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import PendingRollbackError

from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_budget
from app.services.ctem.scoping import scope_gate_store as store


def test_a_dead_session_is_raised_to_the_pass() -> None:
    with pytest.raises(PendingRollbackError):
        store._raise_if_session_unusable(
            PendingRollbackError("Can't reconnect until invalid transaction is rolled back")
        )


def test_a_row_error_stays_the_rows_own() -> None:
    # Unchanged decision input: an ordinary read error is still logged and the row read as failed by its caller.
    store._raise_if_session_unusable(ValueError("bad payload"))
    store._raise_if_session_unusable(RuntimeError("OpenCTI answered 500"))


@pytest.mark.asyncio
async def test_evidence_inventory_read_raises_a_dead_session(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _dead(*_a: Any, **_k: Any) -> Any:
        raise PendingRollbackError("Can't reconnect until invalid transaction is rolled back")

    monkeypatch.setattr(store, "_session_cached", _dead)
    monkeypatch.setattr(store.gate, "profile_assets_capped", lambda _p: True)
    monkeypatch.setattr(store.gate, "evidence_hosts_past_cap", lambda _p, _f: ["host.corp.example"])
    monkeypatch.setattr(store.gate, "evidence_identities_past_cap", lambda _p, _f: ([], []))
    monkeypatch.setattr(store.gate, "SignalFacts", SimpleNamespace)
    facts = SimpleNamespace(evidence_inventory=None, source_provider="", evidence={})
    row = SimpleNamespace(id="row-1", organization_id="org-1")
    with pytest.raises(PendingRollbackError):
        await store._with_evidence_inventory(None, row, facts, object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_evidence_inventory_read_keeps_a_row_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fails(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("statement timeout")

    monkeypatch.setattr(store, "_session_cached", _fails)
    monkeypatch.setattr(store.gate, "profile_assets_capped", lambda _p: True)
    monkeypatch.setattr(store.gate, "evidence_hosts_past_cap", lambda _p, _f: ["host.corp.example"])
    monkeypatch.setattr(store.gate, "evidence_identities_past_cap", lambda _p, _f: ([], []))
    sentinel = SimpleNamespace(evidence_inventory=None, source_provider="", evidence={})
    monkeypatch.setattr(store.gate, "SignalFacts", SimpleNamespace)
    row = SimpleNamespace(id="row-1", organization_id="org-1")
    # The facts come back as they were: the row's decision input is the one it had before this change.
    assert await store._with_evidence_inventory(None, row, sentinel, object()) is sentinel  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_surface_scan_runs_past_the_cycle_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[int] = []

    async def _paused() -> bool:
        return False

    async def _scan() -> None:
        calls.append(1)
        started.set()
        await release.wait()

    monkeypatch.setattr(passes, "_paused", _paused)
    monkeypatch.setattr(passes, "_run_attack_surface_scan", _scan)
    monkeypatch.setattr(passes, "_attack_surface_scan", [None])

    # The tick returns at once: the scan is not inside the cycle's budget any more.
    await asyncio.wait_for(passes._attack_surface(0.0), timeout=1.0)
    await asyncio.wait_for(started.wait(), timeout=1.0)
    # A second tick while the scan runs starts nothing.
    await passes._attack_surface(0.0)
    assert calls == [1]
    release.set()
    task = passes._attack_surface_scan[0]
    assert task is not None
    await asyncio.wait_for(task, timeout=1.0)
    # Once it ended, the next tick may start the next due scan.
    await passes._attack_surface(0.0)
    await asyncio.sleep(0)
    assert calls == [1, 1]
    nxt = passes._attack_surface_scan[0]
    assert nxt is not None
    await asyncio.wait_for(nxt, timeout=1.0)


@pytest.mark.asyncio
async def test_the_surface_scan_is_bounded_by_its_own_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scheduling import attack_surface_pass

    @contextlib.asynccontextmanager
    async def _session() -> Any:
        yield object()

    async def _slow(_db: Any) -> None:
        await asyncio.sleep(5)

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", _session)
    monkeypatch.setattr(attack_surface_pass, "scheduled_pass", _slow)
    # Stopped at its limit and logged, never raised into the loop.
    await asyncio.wait_for(passes._run_attack_surface_scan(limit=0.05), timeout=2.0)


def test_the_surface_scan_limit_is_past_the_cycle_budget() -> None:
    assert passes.ATTACK_SURFACE_SCAN_SECONDS > pass_budget.PASS_BUDGET_SECONDS + pass_budget.PASS_GRACE_SECONDS
