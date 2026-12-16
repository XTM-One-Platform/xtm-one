# SPDX-License-Identifier: Apache-2.0

"""#5738: the worker never stops claiming work because of its memory.

#5703 paused the worker above 70 % of its memory limit until it fell below 60 %. A CPython worker
rarely gives its freed heap back to the OS, so an idle worker stayed above the resume line and
claimed nothing for hours: every assignment of a production instance stopped and its runs expired
before start. The worker never stops claiming; protect memory with limits, concurrency and leaks
fixed, never by a pause.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from pathlib import Path
from typing import Any

import pytest

from app.services import orchestration_reconciler as reconciler
from app.services import worker_memory

MIB = 1 << 20


def _cgroup_at_99_percent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    limit = 4096 * MIB
    (tmp_path / "memory.max").write_text(str(limit), encoding="utf-8")
    (tmp_path / "memory.current").write_text(str(limit * 99 // 100), encoding="utf-8")
    monkeypatch.setattr(worker_memory, "CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(worker_memory, "_last_sample", (0.0, None))
    monkeypatch.setattr(worker_memory, "SAMPLE_SECONDS", 0.0)
    # Past the claim ramp: every free slot is offered.
    monkeypatch.setattr(worker_memory, "_started_at", -1e9)
    assert worker_memory.used_share() == pytest.approx(0.99)


class _Db:
    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _Session:
    async def __aenter__(self) -> _Db:
        return _Db()

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


async def _claims_of_one_cycle(monkeypatch: pytest.MonkeyPatch, in_flight: int) -> list[int]:
    from app.services import orchestration_engine as engine

    monkeypatch.setattr(reconciler, "async_session", lambda: _Session())
    monkeypatch.setattr(reconciler, "_semaphore_capacity", lambda: 4)

    async def _empty(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(engine, "sweep_deadlines", _empty)
    monkeypatch.setattr(engine, "reclaim_expired_leases", _empty)
    limits: list[int] = []

    async def _claim_due(_db: Any, *, adapter: str, worker_id: str, limit: int, lease_seconds: Any = None) -> list[Any]:
        limits.append(limit)
        return []

    monkeypatch.setattr(engine, "claim_due", _claim_due)

    async def _noop_outbox(_worker_id: str) -> None:
        return None

    monkeypatch.setattr(reconciler, "_drive_outbox", _noop_outbox)

    class _Adapter:
        name = "assignment"

        async def periodic(self, _ctx: Any) -> None:
            return None

    monkeypatch.setattr(reconciler, "registered_adapters", lambda: [_Adapter()])
    sentinels: set[Any] = {object() for _ in range(in_flight)}
    reconciler._execution_tasks.update(sentinels)
    try:
        await reconciler._run_cycle("w1")
    finally:
        reconciler._execution_tasks.difference_update(sentinels)
    return limits


@pytest.mark.parametrize("in_flight", [0, 2], ids=["idle", "runs-in-flight"])
async def test_worker_never_stops_claiming_on_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_flight: int
) -> None:
    """4a: at 99 % of its memory limit, idle or busy, the reconciler claims and the SAQ dequeue returns the job."""
    _cgroup_at_99_percent(tmp_path, monkeypatch)

    assert await _claims_of_one_cycle(monkeypatch, in_flight) == [4 - in_flight]

    from app.core import queue as queue_mod

    cls: Any = queue_mod._teardown_safe_queue_cls()
    base = cls.__mro__[1]

    async def _base_dequeue(self: Any, *args: Any, **kwargs: Any) -> str:
        return "job"

    monkeypatch.setattr(base, "dequeue", _base_dequeue)
    instance: Any = object.__new__(cls)
    assert await cls.dequeue(instance, 0) == "job"


_MEMORY_NAMES = frozenset(
    {"admits", "paused", "thresholds", "used_bytes", "used_share", "limit_bytes", "_sample", "_paused"}
)


def _memory_reads(source: str) -> list[str]:
    """Every ``worker_memory.<name>`` reading of memory in *source*, and every bare call of such a name."""
    found: list[str] = []
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if isinstance(node, ast.Attribute) and node.attr in _MEMORY_NAMES:
            found.append(node.attr)
        if isinstance(node, ast.Name) and node.id in _MEMORY_NAMES:
            found.append(node.id)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "memory_soft_limit" in node.value:
            found.append(node.value)
    return found


def test_no_claim_or_dequeue_path_reads_memory() -> None:
    """4b: the claim and dequeue paths hold no memory-based gate, and the pause itself no longer exists."""
    from app.core import queue as queue_mod
    from app.core.config import settings

    assert _memory_reads(inspect.getsource(reconciler._run_cycle)) == []
    assert _memory_reads(inspect.getsource(reconciler)) == []
    assert _memory_reads(inspect.getsource(queue_mod)) == []
    # The queue does not override SAQ's dequeue at all.
    assert "dequeue" not in queue_mod._teardown_safe_queue_cls().__dict__
    for name in ("admits", "paused", "thresholds", "_paused"):
        assert not hasattr(worker_memory, name), f"worker_memory.{name} came back: the worker never pauses (#5738)"
    for name in ("worker_memory_soft_limit_percent", "worker_memory_resume_percent"):
        assert not hasattr(settings, name), f"{name} came back: the worker never pauses (#5738)"


def test_the_pause_is_documented_as_gone() -> None:
    assert "THE WORKER NEVER STOPS CLAIMING" in (worker_memory.__doc__ or "")
