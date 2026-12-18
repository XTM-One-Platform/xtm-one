"""The garbage collection policy (#4152): a slow collection freezes what it walked, a thaw collects the whole heap.

The decisions are tested on a recording collector with the clocks in hand; one
test runs the real collector of this interpreter in its own process, on a heap of
two million objects, where a collection must walk an eighth of it at most.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.core import gc_policy
from app.core.config import settings
from app.core.gc_policy import GcPolicy

BACKEND_DIR = Path(__file__).resolve().parents[1]


class Clock:
    """A clock the test moves."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class RecordingCollector:
    """The ``gc`` calls the policy makes, in order; ``collect`` runs the callbacks as the collector does."""

    def __init__(self, cpu: Clock) -> None:
        self.callbacks: list[Callable[[str, dict[str, Any]], None]] = []
        self.calls: list[str] = []
        self.threshold: tuple[int, ...] = (2000, 10, 10)
        self.cpu = cpu
        #: What a whole collection costs and finds; ``busy``: another thread is collecting.
        self.cost = 0.0
        self.found = 0
        self.busy = False
        self.enabled = True

    def isenabled(self) -> bool:
        return self.enabled

    def disable(self) -> None:
        self.enabled = False
        self.calls.append("disable")

    def enable(self) -> None:
        self.enabled = True
        self.calls.append("enable")

    def get_threshold(self) -> tuple[int, ...]:
        return self.threshold

    def set_threshold(self, *values: int) -> None:
        self.threshold = tuple(values)

    def freeze(self) -> None:
        self.calls.append("freeze")

    def unfreeze(self) -> None:
        self.calls.append("unfreeze")

    def collect(self) -> int:
        self.calls.append("collect")
        if self.busy:
            return 0
        for callback in list(self.callbacks):
            callback("start", {"generation": 2})
        self.cpu.now += self.cost
        for callback in list(self.callbacks):
            callback("stop", {"generation": 2, "collected": self.found, "uncollectable": 0})
        return self.found


def _policy(**kwargs: Any) -> tuple[GcPolicy, RecordingCollector, Clock, Clock]:
    wall, cpu = Clock(), Clock()
    collector = RecordingCollector(cpu)
    kwargs.setdefault("memory", lambda: None)
    policy = GcPolicy("test", collector=collector, clock=wall, cpu_clock=cpu, **kwargs)
    policy.install()
    return policy, collector, wall, cpu


def _collection(policy: GcPolicy, cpu: Clock, seconds: float, generation: int = 2) -> None:
    """One automatic collection of *seconds* of CPU, as the collector reports it."""
    policy.on_collection("start", {"generation": generation})
    cpu.now += seconds
    policy.on_collection("stop", {"generation": generation, "collected": 0, "uncollectable": 0})


# ── install and stop ────────────────────────────────────────────────────────


def test_install_raises_the_young_threshold_and_stop_gives_the_collector_back() -> None:
    policy, collector, _, _ = _policy(young_threshold=20_000)
    assert collector.threshold == (20_000, 10, 10)
    assert collector.callbacks == [policy.on_collection]
    policy.install()
    assert collector.callbacks == [policy.on_collection], "installed once"
    policy.stop()
    assert collector.threshold == (2000, 10, 10)
    assert collector.callbacks == []


def test_a_young_threshold_of_zero_keeps_pythons() -> None:
    _, collector, _, _ = _policy(young_threshold=0)
    assert collector.threshold == (2000, 10, 10)


# ── a slow collection freezes what it walked ────────────────────────────────


def test_a_failing_startup_freeze_never_fails_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        def freeze_startup_heap(self) -> None:
            raise RuntimeError("collector unavailable")

    monkeypatch.setattr(gc_policy, "_policy", Broken())
    gc_policy.freeze_startup_heap()


def test_a_fast_collection_freezes_nothing() -> None:
    policy, collector, _, cpu = _policy(freeze_after_seconds=0.25)
    _collection(policy, cpu, 0.249)
    assert collector.calls == []
    assert policy.freezes == 0


def test_a_slow_collection_freezes_the_heap_it_walked_whatever_its_generation() -> None:
    policy, collector, _, cpu = _policy(freeze_after_seconds=0.25)
    _collection(policy, cpu, 2.6, generation=2)
    _collection(policy, cpu, 0.7, generation=0)
    assert collector.calls == ["freeze", "freeze"]
    assert policy.freezes == 2
    assert policy.frozen_seconds == 2.6 + 0.7


def test_a_collection_is_timed_on_the_cpu_of_its_thread_not_on_the_wall_clock() -> None:
    """A collection another thread's GIL hold or a throttled container stretched is not a slow one."""
    policy, collector, wall, cpu = _policy(freeze_after_seconds=0.25)
    policy.on_collection("start", {"generation": 2})
    wall.now += 5.0
    cpu.now += 0.01
    policy.on_collection("stop", {"generation": 2, "collected": 0, "uncollectable": 0})
    assert collector.calls == []


def test_a_stop_without_its_start_is_ignored() -> None:
    policy, collector, _, cpu = _policy()
    cpu.now = 50.0
    policy.on_collection("stop", {"generation": 2, "collected": 0, "uncollectable": 0})
    assert collector.calls == []


def test_the_startup_heap_is_collected_once_then_frozen() -> None:
    policy, collector, wall, _ = _policy()
    collector.cost = 0.8
    policy.freeze_startup_heap()
    # Collected whole, frozen, then the collector told its old generation is empty.
    assert collector.calls == ["collect", "freeze", "collect"]
    assert policy.whole_heap_seconds == 0.8
    # Its own collections are not slow collections to freeze after.
    assert policy.freezes == 0
    # Nothing was frozen by a slow collection: a process with a small heap never thaws.
    wall.now = 10 * 86_400
    assert policy.thaw_reason() is None


def test_a_policy_that_is_not_installed_freezes_nothing() -> None:
    cpu = Clock()
    collector = RecordingCollector(cpu)
    policy = GcPolicy("test", collector=collector, clock=Clock(), cpu_clock=cpu, memory=lambda: None)
    policy.freeze_startup_heap()
    assert collector.calls == []


# ── the thaw: the whole heap collected, then frozen again ───────────────────


def test_a_thaw_waits_for_a_freeze_and_for_its_interval() -> None:
    policy, _, wall, cpu = _policy(thaw_interval_seconds=1800)
    wall.now = 5000.0
    assert policy.thaw_reason() is None, "nothing frozen since the last whole-heap collection"
    _collection(policy, cpu, 1.0)
    wall.now = 1799.0
    assert policy.thaw_reason() is None
    wall.now = 1800.0
    assert policy.thaw_reason() == "interval"


def test_a_thaw_collects_the_whole_heap_and_freezes_it_again() -> None:
    policy, collector, wall, cpu = _policy(thaw_interval_seconds=1800)
    _collection(policy, cpu, 1.0)
    collector.calls.clear()
    collector.cost, collector.found = 3.0, 900_000
    wall.now = 2000.0
    assert policy.thaw("interval") == 900_000
    # No automatic collection meanwhile: thawed, collected whole, frozen again, then the
    # collector told its old generation is empty.
    assert collector.calls == ["disable", "unfreeze", "collect", "freeze", "collect", "enable"]
    assert collector.enabled is True
    assert policy.thaws == 1
    assert policy.whole_heap_seconds == 3.0
    assert policy.frozen_seconds == 0.0
    # The collections of the thaw itself are not slow collections to freeze after.
    assert policy.freezes == 1
    # Nothing frozen since: no thaw until a slow collection freezes again.
    wall.now = 100_000.0
    assert policy.thaw_reason() is None


def test_a_thaw_that_reclaims_little_waits_twice_as_long_up_to_a_cap() -> None:
    policy, collector, wall, cpu = _policy(thaw_interval_seconds=1800)
    collector.cost, collector.found = 3.0, 1000
    backoffs = []
    for _ in range(5):
        _collection(policy, cpu, 1.0)
        policy.thaw("interval")
        backoffs.append(policy.thaw_backoff)
    assert backoffs == [2, 4, 8, 8, 8]
    _collection(policy, cpu, 1.0)
    at = wall.now
    wall.now = at + 1800 * 8 - 1
    assert policy.thaw_reason() is None
    wall.now = at + 1800 * 8
    assert policy.thaw_reason() == "interval"
    # A thaw that pays for its pause (100,000 objects a second it took) brings the interval back.
    collector.found = 300_000
    policy.thaw("interval")
    assert policy.thaw_backoff == 1


def test_memory_pressure_thaws_before_the_interval() -> None:
    used = {"bytes": 800}
    policy, _, wall, cpu = _policy(thaw_interval_seconds=1800, memory=lambda: (used["bytes"], 1000))
    _collection(policy, cpu, 1.0)
    wall.now = 600.0
    assert policy.thaw_reason() is None, "80 % of the limit is not pressure"
    used["bytes"] = 850
    # #4671: the memory files are read at most every MEMORY_READ_EVERY_SECONDS.
    assert policy.thaw_reason() is None, "the reading of 600 s still holds"
    wall.now = 600.0 + gc_policy.MEMORY_READ_EVERY_SECONDS
    assert policy.thaw_reason() == "memory"
    wall.now = 119.0
    assert policy.thaw_reason() is None, "never twice within two minutes"


def test_an_interval_of_zero_thaws_under_memory_pressure_only() -> None:
    used = {"bytes": 100}
    policy, _, wall, cpu = _policy(thaw_interval_seconds=0, memory=lambda: (used["bytes"], 1000))
    _collection(policy, cpu, 1.0)
    wall.now = 10 * 86_400.0
    assert policy.thaw_reason() is None
    used["bytes"] = 990
    wall.now += gc_policy.MEMORY_READ_EVERY_SECONDS
    assert policy.thaw_reason() == "memory"


def test_the_memory_files_are_read_at_most_every_30_seconds() -> None:
    """#4671: each read is an open on the loop thread; a busy pod read them every 5 s tick."""
    reads = {"count": 0}

    def memory() -> tuple[int, int]:
        reads["count"] += 1
        return (100, 1000)

    policy, _, wall, cpu = _policy(thaw_interval_seconds=0, memory=memory)
    _collection(policy, cpu, 1.0)
    wall.now = 1000.0
    for _ in range(12):  # one minute of 5 s ticks
        assert policy.thaw_reason() is None
        wall.now += gc_policy.TICK_SECONDS
    assert gc_policy.MEMORY_READ_EVERY_SECONDS == 30.0
    assert reads["count"] == 2


def test_the_thaw_line_names_both_spacings(caplog: pytest.LogCaptureFixture) -> None:
    """#4671: "the next one waits Ns" named the interval while memory pressure allows a shorter one."""
    policy, collector, wall, cpu = _policy(thaw_interval_seconds=1800)
    _collection(policy, cpu, 1.0)
    collector.cost, collector.found = 1.0, 500_000
    wall.now = 1800.0
    with caplog.at_level("INFO", logger="app.gc_policy"):
        policy.thaw("interval")
    line = caplog.records[-1].getMessage()
    assert "waits" not in line
    assert "the next one runs after 1800s, or after 120s under memory pressure" in line


def test_a_thaw_another_threads_collection_preempted_changes_nothing_and_is_tried_again() -> None:
    policy, collector, wall, cpu = _policy(thaw_interval_seconds=1800)
    _collection(policy, cpu, 1.0)
    wall.now = 1800.0
    collector.busy = True
    policy.maintain()
    assert policy.thaws == 0
    assert collector.calls[-4:] == ["collect", "freeze", "collect", "enable"], "left frozen"
    assert policy.thaw_reason() == "interval"
    collector.busy = False
    policy.maintain()
    assert policy.thaws == 1


def test_a_thaw_leaves_a_disabled_collector_disabled() -> None:
    policy, collector, _, cpu = _policy()
    _collection(policy, cpu, 1.0)
    collector.enabled = False
    policy.thaw("interval")
    assert collector.enabled is False
    assert "enable" not in collector.calls


def test_maintain_reports_the_freezes_then_thaws_when_due(caplog: pytest.LogCaptureFixture) -> None:
    policy, collector, wall, cpu = _policy(thaw_interval_seconds=1800)
    _collection(policy, cpu, 0.4)
    _collection(policy, cpu, 0.3)
    with caplog.at_level(logging.INFO, logger="app.gc_policy"):
        wall.now = gc_policy.REPORT_INTERVAL_SECONDS - 1
        policy.maintain()
        assert "froze the heap" not in caplog.text
        wall.now = gc_policy.REPORT_INTERVAL_SECONDS
        policy.maintain()
        assert "2 slow collection(s) froze the heap in the last 300s (longest 0.40s)" in caplog.text
        assert policy.thaws == 0
        wall.now = 1800.0
        policy.maintain()
    assert policy.thaws == 1
    assert "whole heap collected in 0.0s (interval), 0 unreachable object(s) found after 2 freeze(s)" in caplog.text
    assert collector.calls.count("unfreeze") == 1


async def test_the_policy_looks_at_the_collector_from_the_loop_it_was_installed_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gc_policy, "TICK_SECONDS", 0.01)
    wall, cpu = Clock(), Clock()
    collector = RecordingCollector(cpu)
    policy = GcPolicy(
        "test", collector=collector, clock=wall, cpu_clock=cpu, memory=lambda: None, thaw_interval_seconds=1800
    )
    policy.install(asyncio.get_running_loop())
    try:
        _collection(policy, cpu, 1.0)
        wall.now = 1800.0
        for _ in range(100):
            await asyncio.sleep(0.01)
            if policy.thaws:
                break
        assert policy.thaws == 1
    finally:
        policy.stop()
    # Stopped: the collector no longer calls it, and its look at the collector is cancelled.
    assert collector.callbacks == []
    calls = len(collector.calls)
    wall.now = 100_000.0
    await asyncio.sleep(0.05)
    assert len(collector.calls) == calls, "a stopped policy no longer thaws"


# ── the container's memory ──────────────────────────────────────────────────


def _cgroup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, limit: str, stat: str, key: str = "anon") -> None:
    (tmp_path / "limit").write_text(limit, encoding="ascii")
    (tmp_path / "stat").write_text(stat, encoding="ascii")
    monkeypatch.setattr(
        gc_policy,
        "_CGROUP_MEMORY",
        (
            (str(tmp_path / "missing"), str(tmp_path / "stat"), key),
            (str(tmp_path / "limit"), str(tmp_path / "stat"), key),
        ),
    )


def test_container_memory_reads_the_anonymous_memory_and_the_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _cgroup(monkeypatch, tmp_path, "8589934592\n", "file 999\nanon 3221225472\nshmem 5\n")
    assert gc_policy.container_memory() == (3221225472, 8589934592)


def test_container_memory_is_none_without_a_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _cgroup(monkeypatch, tmp_path, "max\n", "anon 3221225472\n")
    assert gc_policy.container_memory() is None
    # cgroup v1 writes "no limit" as a page-rounded 2^63.
    _cgroup(monkeypatch, tmp_path, "9223372036854771712\n", "total_rss 1\n", key="total_rss")
    assert gc_policy.container_memory() is None


# ── the process's policy ────────────────────────────────────────────────────


def test_the_policy_is_never_installed_under_the_test_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session froze its own heap after collection (``conftest.py``): not the policy's to thaw."""
    monkeypatch.setattr(settings, "gc_policy_enabled", True)
    monkeypatch.setattr(gc_policy, "_policy", None)
    assert gc_policy.install_gc_policy("web") is None
    assert gc_policy._policy is None


class _StubPolicy:
    built: list[_StubPolicy] = []

    def __init__(self, name: str, **kwargs: Any) -> None:
        self.name = name
        self.kwargs = kwargs
        self.calls: list[Any] = []
        _StubPolicy.built.append(self)

    def install(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self.calls.append(("install", loop))

    def freeze_startup_heap(self) -> None:
        self.calls.append("freeze_startup_heap")

    def stop(self) -> None:
        self.calls.append("stop")


def test_the_process_policy_is_built_once_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_StubPolicy, "built", [])
    monkeypatch.setattr(gc_policy, "GcPolicy", _StubPolicy)
    monkeypatch.setattr(gc_policy, "_under_test_runner", lambda: False)
    monkeypatch.setattr(gc_policy, "_policy", None)
    monkeypatch.setattr(settings, "gc_policy_enabled", True)
    monkeypatch.setattr(settings, "gc_young_threshold", 30_000)
    monkeypatch.setattr(settings, "gc_freeze_after_seconds", 0.5)
    monkeypatch.setattr(settings, "gc_thaw_interval_seconds", 900)

    installed: Any = gc_policy.install_gc_policy("web")
    assert gc_policy.install_gc_policy("web") is installed
    assert len(_StubPolicy.built) == 1, "built once"
    policy = _StubPolicy.built[0]
    assert installed is policy
    assert policy.name == "web"
    assert policy.kwargs == {"young_threshold": 30_000, "freeze_after_seconds": 0.5, "thaw_interval_seconds": 900}
    gc_policy.freeze_startup_heap()
    gc_policy.stop_gc_policy()
    assert policy.calls == [("install", None), ("install", None), "freeze_startup_heap", "stop"]
    assert gc_policy._policy is None
    # Stopped: the startup freeze of a process without a policy does nothing.
    gc_policy.freeze_startup_heap()
    gc_policy.stop_gc_policy()
    assert policy.calls[-1] == "stop"


def test_the_worker_collects_the_whole_heap_under_memory_pressure_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """#6163: the worker's interval thaws stopped its loop 5 to 15 s; it reads its own interval, 0 by default."""
    monkeypatch.setattr(_StubPolicy, "built", [])
    monkeypatch.setattr(gc_policy, "GcPolicy", _StubPolicy)
    monkeypatch.setattr(gc_policy, "_under_test_runner", lambda: False)
    monkeypatch.setattr(gc_policy, "_policy", None)
    monkeypatch.setattr(settings, "gc_policy_enabled", True)
    monkeypatch.setattr(settings, "gc_thaw_interval_seconds", 1800)
    monkeypatch.setattr(settings, "gc_worker_thaw_interval_seconds", 0)

    installed: Any = gc_policy.install_gc_policy("worker")
    assert installed is _StubPolicy.built[0]
    assert installed.kwargs["thaw_interval_seconds"] == 0
    gc_policy.stop_gc_policy()


def test_the_policy_is_off_when_the_setting_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gc_policy, "GcPolicy", _StubPolicy)
    monkeypatch.setattr(gc_policy, "_under_test_runner", lambda: False)
    monkeypatch.setattr(gc_policy, "_policy", None)
    monkeypatch.setattr(settings, "gc_policy_enabled", False)
    assert gc_policy.install_gc_policy("web") is None


def test_a_policy_that_cannot_be_installed_never_fails_startup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A process without the policy collects as Python does: it still starts."""

    def refuse(name: str, **kwargs: Any) -> GcPolicy:
        raise RuntimeError("collector unavailable")

    monkeypatch.setattr(gc_policy, "GcPolicy", refuse)
    monkeypatch.setattr(gc_policy, "_under_test_runner", lambda: False)
    monkeypatch.setattr(gc_policy, "_policy", None)
    monkeypatch.setattr(settings, "gc_policy_enabled", True)
    with caplog.at_level(logging.WARNING, logger="app.gc_policy"):
        assert gc_policy.install_gc_policy("web") is None
    assert "Garbage collection policy 'web' could not be installed" in caplog.text
    assert gc_policy._policy is None


def test_the_settings_are_clamped() -> None:
    from app.core.config import Settings

    loaded = Settings(
        gc_young_threshold=-5,
        gc_freeze_after_seconds=0.0,
        gc_thaw_interval_seconds=-1,
        gc_worker_thaw_interval_seconds=100_000,
    )
    assert (loaded.gc_young_threshold, loaded.gc_freeze_after_seconds, loaded.gc_thaw_interval_seconds) == (0, 0.01, 0)
    assert loaded.gc_worker_thaw_interval_seconds == 86_400
    defaults = Settings()
    assert defaults.gc_policy_enabled is True
    assert defaults.gc_worker_thaw_interval_seconds == 0, "#6163: the worker thaws under memory pressure only"
    assert (defaults.gc_young_threshold, defaults.gc_freeze_after_seconds, defaults.gc_thaw_interval_seconds) == (
        10_000,
        0.1,
        1800,
    )


# ── the real collector, on a production-sized heap ──────────────────────────

_REAL_COLLECTOR = textwrap.dedent(
    """
    import gc
    import json
    import weakref

    from app.core.gc_policy import GcPolicy

    # Every collection of 100,000 young objects costs over the 1 ms floor on any machine,
    # so each one is a "slow" collection whatever runs this test.
    policy = GcPolicy("guard", young_threshold=100_000, freeze_after_seconds=0.001, thaw_interval_seconds=1800)
    policy.install()
    policy.freeze_startup_heap()
    startup = gc.get_freeze_count()

    # Two million tracked objects that stay alive: the size of a matcher stack and its case views.
    heap = [{"id": number, "software": [number, str(number)]} for number in range(1_000_000)]
    walked = len(gc.get_objects())
    frozen = gc.get_freeze_count() - startup


    class Node:
        pass


    # A cycle frozen alive, then dropped: reference counting cannot free it, a collection skips it.
    one, other = Node(), Node()
    one.other, other.other = other, one
    probe = weakref.ref(one)
    gc.freeze()
    del one, other
    gc.collect()
    kept_while_frozen = probe() is not None
    found = policy.thaw("guard")
    print(
        json.dumps(
            {
                "threshold": gc.get_threshold()[0],
                "freezes": policy.freezes,
                "walked": walked,
                "frozen": frozen,
                "kept_while_frozen": kept_while_frozen,
                "found": found,
                "reclaimed_by_thaw": probe() is None,
                "frozen_after_thaw": gc.get_freeze_count(),
                "walked_after_thaw": len(gc.get_objects()),
                "thaws": policy.thaws,
                "heap": len(heap),
            }
        )
    )
    """
)


def test_on_a_production_sized_heap_a_collection_walks_an_eighth_of_it_at_most() -> None:
    """The regression guard of #4152: the pause follows what is new, never the two million objects alive."""
    done = subprocess.run(  # noqa: S603 - our own interpreter, a fixed script
        [sys.executable, "-c", _REAL_COLLECTOR], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-2000:]
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    assert seen["heap"] == 1_000_000
    assert seen["threshold"] == 100_000
    assert seen["freezes"] >= 10
    # What a full collection would walk now, against the 2,000,001 objects the heap holds.
    assert seen["frozen"] >= 1_750_000, seen
    assert seen["walked"] <= 250_000, seen
    # The one thing a frozen heap keeps is a cycle that died frozen: the thaw finds it and freezes the rest again.
    assert seen["kept_while_frozen"] is True
    assert seen["found"] >= 2 and seen["reclaimed_by_thaw"] is True
    assert seen["thaws"] == 1
    assert seen["frozen_after_thaw"] >= 2_000_000 and seen["walked_after_thaw"] <= 250_000, seen
