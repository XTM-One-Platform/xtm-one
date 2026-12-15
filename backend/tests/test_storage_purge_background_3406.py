"""purge_platform_storage in the background (#3406): a run id, one at a time, progress per category."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from app.services import storage_purge


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.data.pop(key, None)


class _Session:
    committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def commit(self) -> None:
        self.committed = True

    async def get(self, _model, _id):
        return SimpleNamespace(id=_id, is_admin=True)


def test_only_a_small_single_category_purge_runs_in_the_call() -> None:
    assert not storage_purge.runs_in_background(["agent_check"], 1000)
    assert storage_purge.runs_in_background(["agent_check"], 1001)
    assert storage_purge.runs_in_background(["agent_check", "unused_shot"], 10)
    assert storage_purge.runs_in_background(None, 10)


def _world(monkeypatch: Any) -> tuple[_Redis, list[dict[str, Any]], list[dict[str, Any]]]:
    redis = _Redis()
    queued: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []

    async def client():
        return redis

    async def create_execution(_db: Any, *, adapter: str, payload: dict[str, Any], max_attempts: int) -> None:
        queued.append({"adapter": adapter, "payload": payload, "max_attempts": max_attempts})

    async def wake() -> None:
        return None

    async def audit(_db, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr("app.core.redis.redis_client", client)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    monkeypatch.setattr("app.services.orchestration_engine.create_execution", create_execution)
    monkeypatch.setattr("app.services.orchestration_engine.notify_orchestration_wake", wake)
    monkeypatch.setattr("app.services.audit.log_audit", audit)
    return redis, queued, audits


def test_a_purge_is_a_durable_execution_one_at_a_time_with_progress(monkeypatch: Any) -> None:
    from app.services.orchestration_adapters.storage_purge import \
        StoragePurgeAdapter

    redis, queued, audits = _world(monkeypatch)
    seen: list[dict[str, Any] | None] = []

    async def purge(_db, *, older_than_days, dry_run, categories, limit, on_category=None, on_batch=None, now=None):
        report: dict[str, Any] = {"dry_run": dry_run, "categories": {}}
        for name in categories:
            tally = {"count": 1, "bytes": 10, "more": False}
            report["categories"][name] = tally
            await on_category(name, tally)
            # The progress is readable while the purge goes on.
            seen.append(await storage_purge.read(queued[0]["payload"]["run_id"]))
        report["total_bytes"] = 10 * len(categories)
        report["more"] = False
        return report

    monkeypatch.setattr(storage_purge, "purge", purge)
    adapter = StoragePurgeAdapter()
    ctx: Any = SimpleNamespace()

    async def scenario():
        started = await storage_purge.start(
            user_id="00000000-0000-4000-8000-000000000001",
            older_than_days=3,
            dry_run=False,
            categories=["agent_check", "unused_shot"],
            limit=5000,
        )
        assert started["status"] == "running" and started["categories_pending"] == ["agent_check", "unused_shot"]
        assert queued[0]["adapter"] == "storage_purge" and queued[0]["max_attempts"] == 1
        # A second purge while the first runs is refused with the running one's id.
        busy = await storage_purge.start(user_id="u", older_than_days=1, dry_run=True, categories=None, limit=10)
        assert busy["status"] == "busy" and busy["run_id"] == started["run_id"] and len(queued) == 1
        result = await adapter.execute(ctx, SimpleNamespace(payload=queued[0]["payload"]))
        assert result.kind == "completed"
        return started["run_id"], await storage_purge.read(started["run_id"])

    run_id, done = asyncio.run(scenario())
    assert seen[0]["status"] == "running" and seen[0]["categories_pending"] == ["unused_shot"]
    assert (
        done["status"] == "done"
        and done["total_bytes"] == 20
        and set(done["categories"]) == {"agent_check", "unused_shot"}
    )
    # Applied: audited with the run id; the slot is free again.
    assert audits and audits[0]["details"]["run_id"] == run_id
    assert "storage_purge:active" not in redis.data


def test_a_failed_or_dead_lettered_purge_is_written_failed_and_frees_the_slot(monkeypatch: Any) -> None:
    from app.services.orchestration_adapters.storage_purge import \
        StoragePurgeAdapter

    redis, queued, _audits = _world(monkeypatch)

    async def purge(*_a, on_category=None, **_k):
        await on_category("agent_check", {"count": 2, "bytes": 5})
        raise RuntimeError("store refused")

    monkeypatch.setattr(storage_purge, "purge", purge)
    adapter = StoragePurgeAdapter()
    ctx: Any = SimpleNamespace()

    async def failing():
        await storage_purge.start(user_id="u", older_than_days=1, dry_run=False, categories=None, limit=10)
        payload = queued[-1]["payload"]
        result = await adapter.execute(ctx, SimpleNamespace(payload=payload))
        assert result.kind == "failed" and not result.retryable
        return await storage_purge.read(payload["run_id"])

    failed = asyncio.run(failing())
    assert failed["status"] == "failed" and failed["categories"] == {"agent_check": {"count": 2, "bytes": 5}}
    assert "storage_purge:active" not in redis.data

    async def dead_lettered():
        await storage_purge.start(user_id="u", older_than_days=1, dry_run=True, categories=None, limit=10)
        payload = queued[-1]["payload"]
        await adapter.on_dead_letter(ctx, SimpleNamespace(payload=payload, last_error="deadline"))
        return await storage_purge.read(payload["run_id"])

    lost = asyncio.run(dead_lettered())
    assert lost["status"] == "failed" and lost["error"] == "deadline"
    assert "storage_purge:active" not in redis.data


def test_a_run_cut_mid_category_keeps_the_batches_it_committed(monkeypatch: Any) -> None:
    from app.services.orchestration_adapters.storage_purge import \
        StoragePurgeAdapter

    _redis, queued, _audits = _world(monkeypatch)

    async def purge(*_a, on_category=None, on_batch=None, **_k):
        await on_category("agent_check", {"count": 2, "bytes": 5})
        # unused_shot committed one batch, then the store fails on the next.
        await on_batch("unused_shot", {"count": 500, "bytes": 70})
        raise RuntimeError("store refused")

    monkeypatch.setattr(storage_purge, "purge", purge)
    adapter = StoragePurgeAdapter()

    async def scenario():
        await storage_purge.start(
            user_id="u", older_than_days=1, dry_run=False, categories=["agent_check", "unused_shot"], limit=5000
        )
        payload = queued[-1]["payload"]
        await adapter.execute(SimpleNamespace(), SimpleNamespace(payload=payload))
        return await storage_purge.read(payload["run_id"])

    failed = asyncio.run(scenario())
    assert failed["status"] == "failed"
    assert failed["categories"]["agent_check"] == {"count": 2, "bytes": 5}
    assert failed["categories"]["unused_shot"] == {"count": 500, "bytes": 70, "partial": True}


def test_each_committed_batch_reports_its_tally() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def on_batch(name: str, tally: dict[str, Any]) -> None:
        seen.append((name, dict(tally)))

    batch = storage_purge._for_category(on_batch, "figure_still")
    assert storage_purge._for_category(None, "figure_still") is None
    assert batch is not None

    async def report() -> None:
        await batch({"count": 3})

    asyncio.run(report())
    assert seen == [("figure_still", {"count": 3})]


def test_the_tool_starts_a_large_purge_and_reads_a_run(monkeypatch: Any) -> None:
    from app.services.builtin_tools import platform_admin

    admin = {"on": False}
    started: list[dict[str, Any]] = []

    async def _admin(_db, _user_id):
        return SimpleNamespace(id="u1", is_admin=True) if admin["on"] else None

    async def start(**named):
        started.append(named)
        return {"run_id": "p1", "status": "running"}

    async def read(run_id):
        return {"run_id": run_id, "status": "done"} if run_id == "p1" else None

    async def purge(*_a, **_k):
        raise AssertionError("a large purge never runs in the call")

    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    monkeypatch.setattr(platform_admin, "_admin", _admin)
    monkeypatch.setattr(storage_purge, "start", start)
    monkeypatch.setattr(storage_purge, "read", read)
    monkeypatch.setattr(storage_purge, "purge", purge)
    _defs, handlers = platform_admin.build_platform_admin_tools("00000000-0000-4000-8000-000000000001")
    handler = handlers[platform_admin.PURGE_PLATFORM_STORAGE]
    assert asyncio.run(handler(run_id="p1")).startswith("Error 403")
    admin["on"] = True
    answer = json.loads(asyncio.run(handler(older_than_days=2, limit=20000)))
    assert answer == {"run_id": "p1", "status": "running"}
    assert started[0]["user_id"] == "u1" and started[0]["limit"] == 20000 and started[0]["dry_run"] is True
    assert json.loads(asyncio.run(handler(run_id="p1")))["status"] == "done"
    assert asyncio.run(handler(run_id="p2")).startswith("Error: no storage purge p2")
