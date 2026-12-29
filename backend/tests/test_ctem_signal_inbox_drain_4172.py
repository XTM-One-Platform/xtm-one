# SPDX-License-Identifier: Apache-2.0

"""The signal inbox drains a large catch-up and never counts a cancellation as an attempt (#4172).

On ctem.one (build 72f4afe7) every pass recorded 0 to 2 deliveries of a 1.09M backlog, each pass
deferred 198 rows, and passes were cancelled past their 30 s budget: the delivery that started
building the organization's software profile was cancelled at RECORD_TIMEOUT_SECONDS with the
build, so the next delivery started it again; a cancelled pass left its claimed batch with an
extra attempt. No DB: the inbox session and the recorder are doubles.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import inbox_drain
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_budget
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import gate_reads, read_cache
from app.services.ctem.scoping import scope_gate_store as gate_store
from app.services.ctem.signals import signal_inbox as inbox


@pytest.fixture(autouse=True)
def _one_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """These doubles answer every claim with the same rows: one drain worker (#4280 tests the workers)."""
    monkeypatch.setattr(inbox, "DRAIN_WORKERS", 1)


def _rows(count: int, attempts: int = 0) -> list[Any]:
    return [
        SimpleNamespace(
            id=i,
            provider="openaev",
            integration_id="i",
            event_key="update",
            payload={},
            verified=True,
            attempts=attempts,
            created_at=i,
        )
        for i in range(count)
    ]


class _Inbox:
    """The inbox table: a claim sets a lease and spends no attempt (#4280); a retry spends one."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.attempts = {row.id: row.attempts for row in rows}
        self.deleted: list[Any] = []
        self.released: list[Any] = []

    def session(self) -> Any:
        table = self

        class _Session:
            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *_exc: Any) -> bool:
                return False

            async def execute(self, statement: Any) -> Any:
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(table.rows)))

            async def commit(self) -> None:
                return None

        return _Session()

    async def give_back(self, row_ids: list[Any]) -> None:
        self.released.extend(row_ids)

    async def retry(self, row_id: Any, _error: str) -> None:
        self.attempts[row_id] += 1

    async def delete(self, row_id: Any) -> None:
        self.deleted.append(row_id)


def _patch(monkeypatch: pytest.MonkeyPatch, table: _Inbox, record: Any) -> None:
    from app.core import database

    monkeypatch.setattr(database, "async_session", table.session)
    monkeypatch.setattr(inbox_drain, "record", record)
    # #4280: these deliveries name no listener; the recorded_noop pre-filter is not what this test reads.
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    monkeypatch.setattr(inbox, "_delete_many", lambda ids, _one=table.delete: asyncio.gather(*(_one(i) for i in ids)))
    monkeypatch.setattr(inbox, "_give_back", table.give_back)
    monkeypatch.setattr(inbox, "_retry", table.retry)


async def test_a_pass_cancelled_mid_batch_leaves_every_unreached_row_at_its_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = _Inbox(_rows(5, attempts=2))
    started = asyncio.Event()
    calls = 0

    async def record(*_a: Any, **_k: Any) -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            started.set()
            await asyncio.sleep(60)
        return True

    _patch(monkeypatch, table, record)
    task = asyncio.ensure_future(inbox_drain.drain(5))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Row 0 was recorded and deleted; rows 1 (the one being recorded) to 4 keep 2 attempts, lease released.
    assert table.deleted == [0]
    assert {row_id: table.attempts[row_id] for row_id in range(1, 5)} == dict.fromkeys(range(1, 5), 2)
    assert table.released == [1, 2, 3, 4]


async def test_a_slow_record_never_runs_the_pass_past_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scaled 1:100: a 4 s record, a 5 s timeout, a 20 s budget and a 10 s grace."""
    table = _Inbox(_rows(50))

    async def record(*_a: Any, **_k: Any) -> bool:
        await asyncio.sleep(0.04)
        return True

    async def ready(_deadline: float) -> bool:
        return True

    _patch(monkeypatch, table, record)
    monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(gate_reads, "cached_reads_ready", ready)
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.1)
    outcome: dict[str, Any] = {}

    async def drain_pass(deadline: float) -> None:
        outcome.update(await inbox_drain.drain_within(deadline=deadline))

    started = time.monotonic()
    await passes.run_pass("signal inbox", drain_pass)
    took = time.monotonic() - started
    assert outcome, "the pass was cancelled before it answered its counts"
    assert took < 0.2 + 0.1
    settled = outcome["recorded"] + outcome["retried"] + outcome["deferred"]
    assert outcome["recorded"] > 0 and outcome["deferred"] > 0 and settled == 50
    # Only a timed-out recording spends an attempt; the deferred rows only get their lease back.
    left = [table.attempts[row_id] for row_id in range(50) if row_id not in table.deleted]
    assert sum(left) == outcome["retried"]


async def test_no_batch_is_claimed_without_time_to_record_one_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _Inbox(_rows(3))

    async def record(*_a: Any, **_k: Any) -> bool:
        return True

    _patch(monkeypatch, table, record)
    counts = await inbox_drain.drain(3, deadline=time.monotonic() + inbox.RECORD_TIMEOUT_SECONDS / 2)
    assert counts == {
        "recorded": 0,
        "recorded_noop": 0,
        "retried": 0,
        "dead_lettered": 0,
        "coalesced": 0,
        "absorbed": 0,
        "deferred": 0,
    }
    assert table.attempts == dict.fromkeys(range(3), 0)


async def test_the_gate_reads_are_built_outside_the_recording_and_kept_across_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.uuid4()
    builds: list[Any] = []

    async def primary() -> Any:
        return org

    async def prepare(organization_id: Any) -> None:
        builds.append(organization_id)
        inbox._SHARED_GATE_READS[("profile", organization_id)] = (time.monotonic(), "profile")

    drained: list[Any] = []

    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        drained.append(gate_store._SHARED_READS.get())
        return dict.fromkeys(("recorded", "retried", "dead_lettered", "coalesced", "deferred"), 0)

    monkeypatch.setattr(inbox, "_SHARED_GATE_READS", {})
    monkeypatch.setattr(gate_reads, "_prepare_task", None)
    monkeypatch.setattr(inbox, "_primary_organization_id", primary)
    monkeypatch.setattr(gate_reads, "_prepare", prepare)
    monkeypatch.setattr(inbox_drain, "drain", drain)
    await inbox_drain.drain_within(5.0)
    await inbox_drain.drain_within(5.0)
    # One build for two passes; both passes drained over the same kept reads, the profile in them.
    assert builds == [org]
    assert len(drained) == 2 and drained[0] is drained[1] is inbox._SHARED_GATE_READS
    assert ("profile", org) in drained[0]


async def test_a_build_still_running_at_the_deadline_claims_nothing_and_keeps_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.uuid4()
    release = asyncio.Event()

    async def primary() -> Any:
        return org

    async def prepare(organization_id: Any) -> None:
        await release.wait()
        inbox._SHARED_GATE_READS[("profile", organization_id)] = (time.monotonic(), "profile")

    drained: list[int] = []

    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        drained.append(limit)
        return dict.fromkeys(("recorded", "retried", "dead_lettered", "coalesced", "deferred"), 0)

    monkeypatch.setattr(inbox, "_SHARED_GATE_READS", {})
    monkeypatch.setattr(gate_reads, "_prepare_task", None)
    monkeypatch.setattr(inbox, "_primary_organization_id", primary)
    monkeypatch.setattr(gate_reads, "_prepare", prepare)
    monkeypatch.setattr(inbox_drain, "drain", drain)
    await inbox_drain.drain_within(0.05)
    assert drained == [] and gate_reads._prepare_task is not None and not gate_reads._prepare_task.done()
    release.set()
    await inbox_drain.drain_within(1.0)
    assert drained == [inbox.DRAIN_BATCH] and gate_reads._prepare_task is None


async def test_a_refresh_never_blocks_the_pass_while_the_kept_copy_is_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.uuid4()
    release = asyncio.Event()
    builds: list[Any] = []

    async def primary() -> Any:
        return org

    async def prepare(organization_id: Any) -> None:
        builds.append(organization_id)
        await release.wait()
        inbox._SHARED_GATE_READS[("profile", organization_id)] = (time.monotonic(), "refreshed")

    drained: list[int] = []

    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        drained.append(limit)
        return dict.fromkeys(("recorded", "retried", "dead_lettered", "coalesced", "deferred"), 0)

    # Kept copy past the refresh margin but still inside READ_CACHE_SECONDS.
    aged = time.monotonic() - (read_cache.READ_CACHE_SECONDS - inbox.PREPARE_MARGIN_SECONDS / 2)
    monkeypatch.setattr(inbox, "_SHARED_GATE_READS", {("profile", org): (aged, "profile")})
    monkeypatch.setattr(gate_reads, "_prepare_task", None)
    monkeypatch.setattr(inbox, "_primary_organization_id", primary)
    monkeypatch.setattr(gate_reads, "_prepare", prepare)
    monkeypatch.setattr(inbox_drain, "drain", drain)
    started = time.monotonic()
    await inbox_drain.drain_within(5.0)
    # The pass recorded on the usable copy at once while the refresh runs in the background.
    assert time.monotonic() - started < 1.0
    assert drained == [inbox.DRAIN_BATCH]
    assert gate_reads._prepare_task is not None and not gate_reads._prepare_task.done()
    await inbox_drain.drain_within(5.0)
    await asyncio.sleep(0)  # let the background refresh start
    # A second pass during the same refresh joins it, never starts another, never waits.
    assert builds == [org] and drained == [inbox.DRAIN_BATCH, inbox.DRAIN_BATCH]
    release.set()
    await gate_reads._prepare_task
    await inbox_drain.drain_within(5.0)
    assert gate_reads._prepare_task is None
    assert inbox._SHARED_GATE_READS[("profile", org)][1] == "refreshed"


def test_a_kept_store_drops_its_stale_values_on_entry() -> None:
    kept: dict[tuple[Any, ...], tuple[float, Any]] = {
        ("profile", "old"): (time.monotonic() - read_cache.READ_CACHE_SECONDS - 1, "stale"),
        ("profile", "new"): (time.monotonic(), "fresh"),
    }
    with gate_store.shared_reads(kept):
        assert gate_store._SHARED_READS.get() is kept
    assert set(kept) == {("profile", "new")}


def test_a_remote_read_is_shared_only_once_it_answered() -> None:
    assert gate_store._shareable(("cve_software", None, ("CVE-1",)), (("x",), "read"))
    assert not gate_store._shareable(("cve_software", None, ("CVE-1",)), ((), "OpenCTI did not answer"))
    assert not gate_store._shareable(("cve_scores", None, ("CVE-1",)), ((None, None, False), "timeout"))
    assert "failed" not in gate_store._SHAREABLE_READS


async def test_the_signal_inbox_pass_is_tracked_with_its_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    tracked: list[tuple[str, dict[str, Any], Any]] = []

    async def track(name: str, settings: dict[str, Any], work: Any) -> Any:
        result = await work
        tracked.append((name, settings, result))
        return result

    async def drain_within(**_k: Any) -> dict[str, int]:
        return {"recorded": 300, "recorded_noop": 0, "retried": 1, "dead_lettered": 0, "coalesced": 4, "deferred": 0}

    monkeypatch.setattr(ctem_pass_runs, "track", track)
    monkeypatch.setattr(inbox_drain, "drain_within", drain_within)
    await passes._signal_inbox(time.monotonic() + 1)
    (name, settings, result) = tracked[0]
    assert name == "signal_inbox" and "signal_inbox" in ctem_pass_runs.PASS_NAMES
    assert settings["record_timeout_seconds"] == inbox.RECORD_TIMEOUT_SECONDS
    assert result["recorded"] == 300


async def test_the_pass_outcomes_answer_the_inbox_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.builtin_tools import ctem_admin
    from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
    from app.services.ctem.sources import evidence_health as ctem_evidence_health
    from app.services.ctem.surface import attack_surface as ctem_attack_surface

    async def none(*_a: Any, **_k: Any) -> Any:
        return None

    async def empty(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def depth() -> int:
        return 1_094_589

    async def read_all() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(ctem_attack_surface, "list_passes", empty)
    monkeypatch.setattr(ctem_attack_surface, "why_no_pass", none)
    monkeypatch.setattr(ctem_inventory_staleness, "last_outcome", none)
    monkeypatch.setattr(ctem_evidence_health, "last_outcome", none)
    monkeypatch.setattr(ctem_pass_runs, "read_all", read_all)
    monkeypatch.setattr(inbox, "depth", depth)
    outcomes = await ctem_admin.pass_outcomes(None, uuid.uuid4())
    assert outcomes["signal_inbox_depth"] == 1_094_589
