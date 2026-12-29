# SPDX-License-Identifier: Apache-2.0

"""#6299: the worker collects its whole heap once its frozen heap has grown, before memory pressure.

On ctem.one (24 Dec 2026, #6553 deployed) the process of the background passes ran organization syncs of 4 to 10
minutes each. Alive when a full collection froze them, they became dead cycles in the permanent generation: its
frozen heap went from 2.2 to 8.6 million objects, 6.4 million of them unreachable, and nothing thawed it until
the container reached 85 % of its limit. The process kept 2.5 GB afterwards for the live heap it held in 1.6 GB.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from app.core import gc_policy
from app.core.gc_policy import GcPolicy

BACKEND_DIR = Path(__file__).resolve().parents[1]
MILLION = 1_000_000


class _Collector:
    """The ``gc`` calls the policy makes: ``frozen`` is the permanent generation, ``dead`` its unreachable part."""

    def __init__(self, frozen: int) -> None:
        self.callbacks: list[Any] = []
        self.frozen = frozen
        self.dead = 0
        self.counted = 0
        #: The CPU a whole collection takes, about a microsecond an object, on the policy's clock.
        self.spend: Any = lambda seconds: None

    def get_threshold(self) -> tuple[int, ...]:
        return (2000, 10, 10)

    def set_threshold(self, *_values: int) -> None:
        return None

    def isenabled(self) -> bool:
        return True

    def enable(self) -> None:
        return None

    def disable(self) -> None:
        return None

    def freeze(self) -> None:
        return None

    def unfreeze(self) -> None:
        return None

    def get_freeze_count(self) -> int:
        self.counted += 1
        return self.frozen

    def collect(self) -> int:
        for callback in list(self.callbacks):
            callback("start", {"generation": 2})
        self.spend(self.frozen / MILLION)
        found, self.dead = self.dead, 0
        self.frozen -= found
        for callback in list(self.callbacks):
            callback("stop", {"generation": 2, "collected": found, "uncollectable": 0})
        return found


class _Worker:
    """A policy with no interval thaw, its clocks and its collector in hand."""

    def __init__(self, live: int, thaw_interval_seconds: float = 0) -> None:
        self.now = 0.0
        self.cpu = 0.0
        self.collector = _Collector(live)
        self.collector.spend = self._spend
        self.policy = GcPolicy(
            "worker",
            freeze_after_seconds=0.1,
            thaw_interval_seconds=thaw_interval_seconds,
            collector=self.collector,
            clock=lambda: self.now,
            cpu_clock=lambda: self.cpu,
            memory=lambda: (1, 100),
            release=lambda: True,
        )
        self.policy.install()
        self.policy.freeze_startup_heap()

    def _spend(self, seconds: float) -> None:
        self.cpu += seconds

    def froze(self, objects: int, dead: int = 0) -> None:
        """A slow full collection froze *objects*, *dead* of them unreachable by now."""
        self.policy.on_collection("start", {"generation": 2})
        self.cpu += 0.5
        self.policy.on_collection("stop", {"generation": 2, "collected": 0, "uncollectable": 0})
        self.collector.frozen += objects
        self.collector.dead += dead

    def thaws_after(self, seconds: float) -> int:
        """The whole-heap collections the 5 s looks of *seconds* ran."""
        before = self.policy.thaws
        end = self.now + seconds
        while self.now < end:
            self.now += gc_policy.TICK_SECONDS
            self.policy.maintain()
        return self.policy.thaws - before


def test_a_frozen_heap_past_its_limit_is_collected_without_memory_pressure() -> None:
    worker = _Worker(live=MILLION)
    worker.froze(900_000, dead=900_000)
    assert worker.thaws_after(3600) == 0, "under the floor of a million objects more"
    worker.froze(200_000, dead=200_000)
    assert worker.thaws_after(180) == 1
    assert worker.collector.frozen == MILLION and worker.collector.dead == 0


def test_a_large_heap_waits_for_half_its_size() -> None:
    worker = _Worker(live=4 * MILLION)
    worker.froze(1_900_000, dead=1_900_000)
    assert worker.thaws_after(3600) == 0
    worker.froze(200_000, dead=200_000)
    assert worker.thaws_after(180) == 1


def test_a_heap_that_does_not_grow_is_never_thawed() -> None:
    """#6163: no thaw on a clock, whatever the freezes and the time."""
    worker = _Worker(live=2 * MILLION)
    for _ in range(24):
        worker.froze(0)
        assert worker.thaws_after(3600) == 0


def test_the_interval_of_the_web_processes_is_unchanged() -> None:
    worker = _Worker(live=MILLION, thaw_interval_seconds=7200)
    worker.froze(5 * MILLION, dead=5 * MILLION)
    assert worker.thaws_after(3600) == 0


def test_a_running_job_is_not_taken_for_the_live_heap() -> None:
    """The heap of a job alive at the first thaw dies with the job: the next thaw takes it, at the same limit."""
    worker = _Worker(live=MILLION)
    worker.froze(3 * MILLION)
    assert worker.thaws_after(130) == 1 and worker.collector.frozen == 4 * MILLION
    worker.froze(0, dead=3 * MILLION)  # the job ended: nothing more is frozen than it left
    assert worker.thaws_after(600) == 1
    assert worker.collector.frozen == MILLION


def test_a_heap_that_really_grew_is_thawed_a_few_times_then_left_alone() -> None:
    worker = _Worker(live=MILLION)
    worker.froze(3 * MILLION)
    thaws = 0
    for _ in range(12):
        # Garbage worth its pause at every collection: it does not make a live heap smaller.
        worker.froze(500_000, dead=500_000)
        thaws += worker.thaws_after(600)
    # Three to take the heap as live, then one per half of it in new garbage: never one every two minutes (3,600 s / 120).
    assert 3 <= thaws <= 5
    assert worker.policy.thaw_backoff == 1, "the floor is the new heap, its next growth is seen at once"
    worker.froze(2_100_000, dead=2_100_000)
    assert worker.thaws_after(180) == 1


def _raised_by_a_job(worker: _Worker, objects: int) -> None:
    """A job long enough for the growth thaws to take its working set as the live heap."""
    for _ in range(3):
        worker.froze(objects)
        objects = 0
        worker.thaws_after(600)


def test_the_garbage_of_a_long_job_is_collected_when_it_ends() -> None:
    """ctem.one, 26 Dec 2026: thaws during the syncs raised the limit, 1.9 million dead objects stayed under it."""
    worker = _Worker(live=1_650_000)
    with worker.policy.long_job():
        _raised_by_a_job(worker, 1_850_000)
        assert worker.policy._frozen_limit() > 5 * MILLION, "the job's heap was taken as the live one"
    worker.froze(0, dead=1_850_000)
    assert worker.thaws_after(180) == 1
    assert worker.collector.frozen == 1_650_000
    # The limit is measured from what is left, so the next growth is seen where the first one was.
    worker.froze(1_100_000, dead=1_100_000)
    assert worker.thaws_after(180) == 1


def test_a_job_the_last_thaw_froze_is_collected_with_nothing_frozen_since() -> None:
    worker = _Worker(live=MILLION)
    with worker.policy.long_job():
        _raised_by_a_job(worker, 3 * MILLION)
    worker.collector.dead = 3 * MILLION
    assert worker.thaws_after(180) == 1 and worker.collector.frozen == MILLION


def test_a_job_end_walks_nothing_when_the_heap_did_not_grow_or_the_job_was_short() -> None:
    """#6163: the sync loop looks for due syncs every minute; an empty look never stops the process."""
    worker = _Worker(live=2 * MILLION)
    for _ in range(24):
        with worker.policy.long_job():
            worker.froze(0)
            worker.now += 600
        assert worker.thaws_after(3600) == 0
    with worker.policy.long_job():
        _raised_by_a_job(worker, 3 * MILLION)
    worker.policy._job_ended = False
    with worker.policy.long_job():
        worker.now += gc_policy.LONG_JOB_SECONDS / 2
    assert worker.thaws_after(3600) == 0


def test_a_heap_that_grew_for_good_is_walked_once_when_jobs_end() -> None:
    worker = _Worker(live=MILLION)
    with worker.policy.long_job():
        _raised_by_a_job(worker, 3 * MILLION)
    assert worker.thaws_after(180) == 1 and worker.collector.frozen == 4 * MILLION
    for _ in range(12):
        with worker.policy.long_job():
            worker.froze(0)
            worker.now += 600
        assert worker.thaws_after(600) == 0


def test_the_heap_is_not_measured_while_another_long_job_runs() -> None:
    worker = _Worker(live=MILLION)
    with worker.policy.long_job():
        with worker.policy.long_job():
            _raised_by_a_job(worker, 3 * MILLION)
        worker.froze(0)
        assert worker.thaws_after(180) == 1
    worker.froze(0, dead=3 * MILLION)
    assert worker.thaws_after(180) == 1 and worker.collector.frozen == MILLION


MIB = 1024 * 1024


def _job_that_leaves(worker: _Worker, resident: int, seconds: float = 600) -> None:
    """A long job whose heap stays under the frozen limit and after which the process holds *resident* bytes."""
    with worker.policy.long_job():
        worker.now += seconds
        worker.policy._resident = lambda: resident


def test_the_memory_a_long_job_left_is_collected_once_its_caches_expired(caplog: pytest.LogCaptureFixture) -> None:
    """ctem.one, 27 Dec 2026: 850 MiB more for an hour after the syncs, 400,000 frozen objects, under every limit."""
    worker = _Worker(live=1_650_000)
    worker.policy._resident = lambda: 1070 * MIB
    _job_that_leaves(worker, 1920 * MIB)
    worker.froze(400_000, dead=400_000)
    assert worker.thaws_after(gc_policy.JOB_MEMORY_AFTER_SECONDS - 60) == 0
    with caplog.at_level("INFO", logger="app.gc_policy"):
        assert worker.thaws_after(120) == 1
    assert worker.collector.frozen == 1_650_000
    lines = [r.getMessage() for r in caplog.records]
    assert any("1070 MiB before its long jobs, 1920 MiB 15 min after" in line for line in lines)
    assert any("(job memory), 400000 unreachable" in line for line in lines)


def test_jobs_one_after_the_other_are_measured_from_before_the_first() -> None:
    """The sync loop looks every minute: its empty looks between two syncs never move the starting point."""
    worker = _Worker(live=MILLION)
    worker.policy._resident = lambda: 1000 * MIB
    for resident in (1300, 1600):
        _job_that_leaves(worker, resident * MIB)
        for _ in range(5):
            assert worker.thaws_after(60) == 0
            _job_that_leaves(worker, resident * MIB, seconds=0)
    assert worker.thaws_after(gc_policy.JOB_MEMORY_AFTER_SECONDS) == 1


def test_memory_alive_for_good_is_walked_once_and_a_small_rise_never() -> None:
    worker = _Worker(live=MILLION)
    worker.policy._resident = lambda: 1000 * MIB
    _job_that_leaves(worker, 1400 * MIB)
    assert worker.thaws_after(3600) == 0
    _job_that_leaves(worker, 2000 * MIB)
    assert worker.thaws_after(3600) == 1
    for _ in range(12):
        _job_that_leaves(worker, 2000 * MIB)
        assert worker.thaws_after(3600) == 0


def test_the_memory_of_a_job_is_not_measured_while_another_runs() -> None:
    worker = _Worker(live=MILLION)
    worker.policy._resident = lambda: 1000 * MIB
    _job_that_leaves(worker, 2000 * MIB)
    with worker.policy.long_job():
        assert worker.thaws_after(3600) == 0
    assert worker.thaws_after(gc_policy.JOB_MEMORY_AFTER_SECONDS + 60) == 1


def test_a_process_with_an_interval_thaw_ignores_the_end_of_a_job() -> None:
    worker = _Worker(live=MILLION, thaw_interval_seconds=7200)
    with worker.policy.long_job():
        worker.froze(5 * MILLION, dead=5 * MILLION)
        worker.now += 600
    assert worker.thaws_after(3600) == 0


async def test_the_syncs_and_the_scanner_runs_are_long_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.services import background_role, organizations
    from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings
    from app.services.ctem.sources import schedule
    from app.services.inventory import sync

    worker = _Worker(live=MILLION)
    monkeypatch.setattr(gc_policy, "_policy", worker.policy)
    seen: list[int] = []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    async def _due(_db: Any) -> int:
        seen.append(worker.policy._long_jobs)
        return 1

    async def _no_primary(_db: Any) -> None:
        seen.append(worker.policy._long_jobs)

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(sync, "run_due_syncs", _due)
    monkeypatch.setattr(organizations, "get_primary", _no_primary)
    assert await background_role.run_due_syncs_once() == 1
    await schedule.run_now(ctem_scanner_findings.schedule_of("defender"), ())
    assert seen == [1, 1] and worker.policy._long_jobs == 0


def test_the_frozen_objects_are_counted_once_a_minute_at_most() -> None:
    worker = _Worker(live=2 * MILLION)
    worker.froze(10)
    worker.collector.counted = 0
    # The memory sample counts them too, every ten minutes.
    worker.thaws_after(540)
    assert worker.collector.counted <= 540 / gc_policy.FROZEN_COUNT_EVERY_SECONDS


def test_a_growth_collection_names_its_reason_and_the_next_limit(caplog: pytest.LogCaptureFixture) -> None:
    # Installed at INFO too: the install line also says "whole heap collected", whatever level a test before left.
    with caplog.at_level("INFO", logger="app.gc_policy"):
        worker = _Worker(live=MILLION)
        worker.froze(2 * MILLION, dead=2 * MILLION)
        worker.thaws_after(130)
    lines = [r.getMessage() for r in caplog.records]
    line = next(line for line in lines if "whole heap collected in " in line)
    assert "(growth), 2000000 unreachable" in line and "past 2000000 frozen objects" in line


_SOAK = textwrap.dedent(
    """
    import gc
    import json
    import os
    import sys

    from app.core import gc_policy
    from app.core.gc_policy import GcPolicy

    #: The syncs the soak runs, the steps of one, and the rows a step keeps until its sync ends.
    SYNCS, STEPS, ROWS = 24, 10, 6_000
    GROWTH = sys.argv[1] == "growth"

    gc_policy.FROZEN_GROWTH_MIN_OBJECTS = 100_000 if GROWTH else 10**12
    clock = [0.0]


    class Row:
        def __init__(self, n):
            self.state = {"obj": self, "n": n}
            self.text = "x" * 300 + str(n)


    def resident():
        with open("/proc/self/statm") as handle:
            return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


    # The worker's policy: no interval thaw, and a container that never comes under memory pressure.
    policy = GcPolicy("worker", young_threshold=10_000, freeze_after_seconds=0.001, thaw_interval_seconds=0,
                      clock=lambda: clock[0], memory=lambda: (1, 100))
    policy.install()
    policy.freeze_startup_heap()
    startup = gc.get_freeze_count()
    kept, frozen, memory = [], [], []
    for sync in range(SYNCS):
        working = []
        for step in range(STEPS):
            working.append([Row(n) for n in range(ROWS)])
            if step == STEPS // 2:
                gc.collect()  # a full collection falls in the middle of every sync, as on ctem.one
            clock[0] += 30.0
            policy.maintain()
        kept.append(Row(-sync))
        del working
        clock[0] += 60.0
        policy.maintain()
        frozen.append(gc.get_freeze_count() - startup)
        memory.append(resident())
    policy.stop()
    gc.unfreeze()
    print(json.dumps({"frozen": frozen, "memory": memory, "thaws": policy.thaws, "pinned": gc.collect()}))
    """
)


def _soak(mode: str) -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 - our own interpreter, a fixed script
        [sys.executable, "-c", _SOAK, mode], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-2000:]
    seen: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return seen


@pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="reads the resident set of Linux")
def test_the_worker_stays_flat_over_long_syncs() -> None:
    """The regression guard: the real collector, long syncs, no memory pressure; without growth the heap climbs."""
    before, after = _soak("pressure-only"), _soak("growth")
    assert before["thaws"] == 0 and before["frozen"][-1] > 4 * before["frozen"][2], before
    assert after["thaws"] >= 1, after
    # One sync's cycles at most past the limit, whatever the number of syncs, and a flat resident set.
    assert max(after["frozen"][12:]) <= max(after["frozen"][:12]) * 1.2, after
    assert after["memory"][-1] <= max(after["memory"][:6]) * 1.2, after
    assert after["memory"][-1] < before["memory"][-1] / 2, (before["memory"][-1], after["memory"][-1])
