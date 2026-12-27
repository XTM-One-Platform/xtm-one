# SPDX-License-Identifier: Apache-2.0

"""#6299: a memory thaw names what holds the worker's heap, by type and by process.

The ctem.one worker still reached its 6 GiB limit with #6300 and #6343 deployed (21 Dec 2026): after 02:40Z its
memory thaws every two minutes found 5,000 to 60,000 dead objects while the working set crept from 5.5 GB to the
kill. The heap is alive, and the container runs three interpreters, so the next fix needs the live heap counted
by type, per process, in production. A memory thaw does it, between its whole collection and the freeze that
follows: the one instant ``gc.get_objects()`` sees every tracked object, all of them alive.
"""

from __future__ import annotations

import os
from typing import Any

from app.core import gc_policy
from app.core.gc_policy import (
    HEAP_CENSUS_SPACING_SECONDS,
    MEMORY_SAMPLE_INTERVAL_SECONDS,
    GcPolicy,
    heap_census,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Row:
    pass


class _Collector:
    """The ``gc`` calls a thaw makes; ``collect`` runs the callbacks as the collector does."""

    def __init__(self, objects: list[Any]) -> None:
        self.callbacks: list[Any] = []
        self.calls: list[str] = []
        self.objects = objects
        self.enabled = True

    def isenabled(self) -> bool:
        return self.enabled

    def disable(self) -> None:
        self.enabled = False

    def enable(self) -> None:
        self.enabled = True

    def get_threshold(self) -> tuple[int, ...]:
        return (2000, 10, 10)

    def set_threshold(self, *_values: int) -> None:
        return None

    def freeze(self) -> None:
        self.calls.append("freeze")

    def unfreeze(self) -> None:
        self.calls.append("unfreeze")

    def collect(self) -> int:
        self.calls.append("collect")
        for callback in list(self.callbacks):
            callback("start", {"generation": 2})
        for callback in list(self.callbacks):
            callback("stop", {"generation": 2, "collected": 0, "uncollectable": 0})
        return 0

    def get_objects(self) -> list[Any]:
        self.calls.append("get_objects")
        return list(self.objects)


def _policy(objects: list[Any]) -> tuple[GcPolicy, _Collector, _Clock]:
    wall = _Clock()
    collector = _Collector(objects)
    policy = GcPolicy(
        "worker",
        thaw_interval_seconds=0,
        collector=collector,
        clock=wall,
        cpu_clock=_Clock(),
        memory=lambda: (95, 100),
    )
    policy._resident = lambda: 3 * 1048576 * 1024
    policy.install()
    return policy, collector, wall


def test_heap_census_ranks_the_types_by_count() -> None:
    objects: list[Any] = [_Row() for _ in range(5)] + [{} for _ in range(3)] + [[]]
    top = heap_census(objects, top=2)
    assert top == [(f"{__name__}._Row", 5), ("builtins.dict", 3)]


def test_a_memory_thaw_counts_the_heap_between_its_collection_and_the_freeze() -> None:
    policy, collector, _ = _policy([_Row() for _ in range(4)])
    policy.thaw("memory")
    # Counted after the whole collection (only the living are left) and before the freeze (frozen objects are
    # invisible to get_objects).
    assert collector.calls[:4] == ["unfreeze", "collect", "get_objects", "freeze"]
    census = policy.last_census
    assert census is not None
    assert census["tracked"] == 4
    assert census["top"] == [(f"{__name__}._Row", 4)]
    assert census["resident"] == 3 * 1048576 * 1024


def test_the_census_line_names_the_process_memory_and_the_largest_types(caplog: Any) -> None:
    policy, _, _ = _policy([_Row() for _ in range(2)])
    with caplog.at_level("INFO", logger="app.gc_policy"):
        policy.thaw("memory")
    line = next(r.getMessage() for r in caplog.records if "heap census" in r.getMessage())
    assert "process resident 3072 MiB" in line
    assert "2 object(s) tracked" in line
    assert f"{__name__}._Row 2" in line


def test_an_interval_thaw_never_counts() -> None:
    policy, collector, _ = _policy([_Row()])
    policy.thaw("interval")
    assert "get_objects" not in collector.calls
    assert policy.last_census is None


def test_the_census_runs_at_most_once_per_spacing() -> None:
    policy, collector, wall = _policy([_Row()])
    policy.thaw("memory")
    wall.now += HEAP_CENSUS_SPACING_SECONDS - 1
    policy.thaw("memory")
    assert collector.calls.count("get_objects") == 1
    wall.now += 2
    policy.thaw("memory")
    assert collector.calls.count("get_objects") == 2


def test_the_collection_of_a_job_end_always_counts() -> None:
    """ctem.one, 27 Dec 2026: a growth census during the syncs silenced the one that names what they left alive."""
    policy, collector, wall = _policy([_Row()])
    policy.thaw("growth")
    collector.objects = [_Row(), _Row()]
    wall.now += HEAP_CENSUS_SPACING_SECONDS / 2
    policy.thaw(gc_policy.JOB_END)
    census = policy.last_census
    assert census is not None
    assert census["reason"] == gc_policy.JOB_END and census["tracked"] == 2
    # It is the last count: a growth thaw right after it still waits its turn.
    wall.now += HEAP_CENSUS_SPACING_SECONDS / 2
    policy.thaw("growth")
    assert collector.calls.count("get_objects") == 2


def test_a_collector_without_get_objects_thaws_as_before() -> None:
    policy, collector, _ = _policy([_Row()])
    collector.get_objects = None  # type: ignore[assignment,method-assign]
    assert policy.thaw("memory") == 0
    assert policy.last_census is None
    assert collector.calls[:3] == ["unfreeze", "collect", "freeze"]


def test_a_memory_sample_is_logged_on_a_fixed_cadence_from_install_without_pressure(caplog: Any) -> None:
    # The ctem.one worker pods were replaced about hourly (21 Dec 2026): a pressure-gated census gave one sample
    # per pod, never a trend. The sample runs whatever the pressure, with no collection and no heap walk.
    wall = _Clock()
    collector = _Collector([_Row()])
    collector.get_freeze_count = lambda: 1234  # type: ignore[attr-defined]
    policy = GcPolicy(
        "worker",
        thaw_interval_seconds=0,
        collector=collector,
        clock=wall,
        cpu_clock=_Clock(),
        memory=lambda: (10 * 1048576, 100 * 1048576),
    )
    policy._resident = lambda: 512 * 1048576
    policy.install()
    with caplog.at_level("INFO", logger="app.gc_policy"):
        policy.maintain()
        assert policy.last_sample is None
        wall.now += MEMORY_SAMPLE_INTERVAL_SECONDS
        policy.maintain()
        first = policy.last_sample
        wall.now += MEMORY_SAMPLE_INTERVAL_SECONDS - 1
        policy.maintain()
        assert policy.last_sample is first
        wall.now += 1
        policy.maintain()
    assert first is not None
    assert first["resident"] == 512 * 1048576
    assert first["frozen"] == 1234
    assert first["uptime"] == MEMORY_SAMPLE_INTERVAL_SECONDS
    lines = [r.getMessage() for r in caplog.records if "memory sample" in r.getMessage()]
    assert len(lines) == 2
    assert "10 min after install" in lines[0]
    assert "process resident 512 MiB" in lines[0]
    assert "1234 object(s) frozen" in lines[0]
    assert "container 10 of 100 MiB" in lines[0]
    assert "20 min after install" in lines[1]
    # No collection, no walk: the sample never touches the collector.
    assert collector.calls == []


def test_a_collector_without_a_freeze_count_samples_as_unknown(caplog: Any) -> None:
    policy, _, wall = _policy([_Row()])
    wall.now += MEMORY_SAMPLE_INTERVAL_SECONDS
    with caplog.at_level("INFO", logger="app.gc_policy"):
        policy._sample(wall.now)
    assert policy.last_sample is not None
    assert policy.last_sample["frozen"] is None
    assert any("unknown object(s) frozen" in r.getMessage() for r in caplog.records)


def test_the_process_resident_set_is_read_from_statm(tmp_path: Any, monkeypatch: Any) -> None:
    statm = tmp_path / "statm"
    statm.write_text("1000 250 10 1 0 100 0\n", encoding="ascii")
    monkeypatch.setattr(gc_policy, "_PROC_STATM", str(statm))
    monkeypatch.setattr(os, "sysconf", lambda _name: 4096)
    assert gc_policy.process_resident_bytes() == 250 * 4096
    statm.write_text("", encoding="ascii")
    assert gc_policy.process_resident_bytes() is None
