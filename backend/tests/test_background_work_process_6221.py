# SPDX-License-Identifier: Apache-2.0

"""#6221: the worker's background work in a process of its own when the container grants a second CPU."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.services import background_process as bp


def test_auto_takes_a_child_from_two_cpus_on() -> None:
    assert bp.wanted(cpus=1, setting="auto") is False
    assert bp.wanted(cpus=2, setting="auto") is True
    assert bp.wanted(cpus=8, setting="auto") is True


def test_on_and_off_win_over_the_cpus() -> None:
    assert bp.wanted(cpus=1, setting="on") is True
    assert bp.wanted(cpus=16, setting="off") is False


def test_auto_never_spawns_a_child_under_the_test_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "background_work_process", "auto", raising=False)
    monkeypatch.setattr(bp, "container_cpus", lambda: 8)
    assert bp.wanted() is False


def test_an_unknown_setting_reads_as_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "background_work_process", "sometimes", raising=False)
    assert bp.mode() == "auto"


def test_the_cgroup_v2_quota_caps_the_host_cpus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cpu_max = tmp_path / "cpu.max"
    cpu_max.write_text("200000 100000\n")
    monkeypatch.setattr(bp, "_CGROUP_V2_CPU_MAX", str(cpu_max))
    monkeypatch.setattr("os.process_cpu_count", lambda: 16)
    assert bp.container_cpus() == 2
    cpu_max.write_text("100000 100000\n")
    assert bp.container_cpus() == 1
    cpu_max.write_text("max 100000\n")
    assert bp.container_cpus() == 16


def test_6297_auto_spawns_no_child_without_a_cpu_quota(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """#6297: a worker with no CPU limit (the Helm default) keeps the work in the SAQ process, whatever the host's CPUs."""
    cpu_max = tmp_path / "cpu.max"
    cpu_max.write_text("max 100000\n")
    memory_max = tmp_path / "memory.max"
    memory_max.write_text("max\n")
    monkeypatch.setattr(bp, "_CGROUP_V2_CPU_MAX", str(cpu_max))
    monkeypatch.setattr(bp, "_CGROUP_V2_MEMORY_MAX", str(memory_max))
    monkeypatch.setattr("os.process_cpu_count", lambda: 16)
    assert bp.quota_cpus() is None
    assert bp.wanted(setting="auto") is False
    cpu_max.write_text("200000 100000\n")
    assert bp.quota_cpus() == 2
    assert bp.wanted(setting="auto") is True
    # A quota with a 1 GiB memory limit leaves no room for the two children.
    memory_max.write_text("1073741824\n")
    assert bp.wanted(setting="auto") is False


def test_6297_auto_needs_room_in_the_memory_limit_for_two_children() -> None:
    gib = 1024**3
    assert bp.wanted(cpus=4, setting="auto", memory_bytes=gib) is False
    assert bp.wanted(cpus=4, setting="auto", memory_bytes=int(1.5 * gib)) is True
    assert bp.wanted(cpus=4, setting="auto", memory_bytes=None) is True
    # ``on`` is the operator's choice and is never refused by the memory limit.
    assert bp.wanted(cpus=4, setting="on", memory_bytes=gib) is True


def test_6297_the_container_memory_limit_is_read_from_cgroup_v2_then_v1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    memory_max = tmp_path / "memory.max"
    v1_limit = tmp_path / "memory.limit_in_bytes"
    monkeypatch.setattr(bp, "_CGROUP_V2_MEMORY_MAX", str(memory_max))
    monkeypatch.setattr(bp, "_CGROUP_V1_MEMORY_LIMIT", str(v1_limit))
    memory_max.write_text("1073741824\n")
    assert bp.container_memory_limit() == 1073741824
    memory_max.write_text("max\n")
    assert bp.container_memory_limit() is None
    memory_max.unlink()
    v1_limit.write_text("2147483648\n")
    assert bp.container_memory_limit() == 2147483648
    v1_limit.write_text("9223372036854771712\n")
    assert bp.container_memory_limit() is None
    v1_limit.unlink()
    assert bp.container_memory_limit() is None


def test_a_child_dying_young_doubles_the_wait_a_healthy_one_resets_it() -> None:
    first = bp.next_backoff(0.0, 1.0)
    assert first == bp.RESTART_BACKOFF_SECONDS
    assert bp.next_backoff(first, 1.0) == first * 2
    assert bp.next_backoff(bp.RESTART_BACKOFF_MAX_SECONDS, 1.0) == bp.RESTART_BACKOFF_MAX_SECONDS
    assert bp.next_backoff(80.0, bp.HEALTHY_SECONDS) == bp.RESTART_BACKOFF_SECONDS


class _FakeChild:
    def __init__(self, lives: int) -> None:
        self.pid = 4242
        self.exitcode: int | None = None
        self._lives = lives
        self.started = False
        self.terminated = False
        self.killed = False

    def start(self) -> None:
        self.started = True

    def is_alive(self) -> bool:
        if self.terminated or self.killed:
            return False
        if self._lives <= 0:
            self.exitcode = 1
            return False
        self._lives -= 1
        return True

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def join(self, timeout: float | None = None) -> None:
        return None


@pytest.mark.asyncio
async def test_a_dead_child_is_started_again_after_its_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bp, "CHECK_SECONDS", 0.25)
    children: list[_FakeChild] = []
    waits: list[float] = []

    def new_child() -> _FakeChild:
        child = _FakeChild(lives=1)
        children.append(child)
        return child

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(children) >= 3 and seconds != bp.CHECK_SECONDS:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await bp.supervise(new_child=new_child, clock=lambda: 0.0, sleep=sleep)
    assert len(children) == 3
    assert all(child.started for child in children)
    backoffs = [wait for wait in waits if wait != bp.CHECK_SECONDS]
    assert backoffs == [bp.RESTART_BACKOFF_SECONDS, bp.RESTART_BACKOFF_SECONDS * 2, bp.RESTART_BACKOFF_SECONDS * 4]


@pytest.mark.asyncio
async def test_the_worker_stop_terminates_the_live_child() -> None:
    child = _FakeChild(lives=10**6)

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    task = asyncio.create_task(bp.supervise(new_child=lambda: child, clock=lambda: 0.0, sleep=sleep))
    for _ in range(5):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert child.terminated is True
    assert child.killed is False


@pytest.mark.asyncio
async def test_the_child_loads_and_keeps_the_per_process_state_the_worker_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of #6285: the spawned child reads the stored security options, the vault providers connected in
    Settings and the model catalog before its loops start, and keeps them current with the refresh loop."""
    from app.llm import model_catalog
    from app.services import security_options
    from app.services.vault import store

    calls: list[str] = []
    loop_started = asyncio.Event()

    async def options() -> bool:
        calls.append("security_options")
        return True

    async def vault() -> bool:
        calls.append("vault_providers")
        raise RuntimeError("database down")

    async def catalog() -> None:
        calls.append("model_catalog")

    async def refresh_loop(interval: float = 0.0) -> None:
        loop_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(security_options, "refresh_security_options_cache", options)
    monkeypatch.setattr(security_options, "run_security_options_refresh_loop", refresh_loop)
    monkeypatch.setattr(store, "refresh_vault_providers", vault)
    monkeypatch.setattr(model_catalog, "refresh_model_catalog", catalog)

    refresher = await bp._prime_process_state()
    await asyncio.wait_for(loop_started.wait(), timeout=1)
    # A failed read (the vault here) never stops the others nor the refresh loop.
    assert calls == ["security_options", "vault_providers", "model_catalog"]
    assert not refresher.done()
    refresher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await refresher
