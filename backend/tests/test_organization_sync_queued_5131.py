"""#5131: an organization sync is followed while it runs and queued, never failed, behind another asset writer.

A run's lock carries its start ("Running since"); a sync due now, or waiting behind another writer of the
organization's assets, reads as queued; a run that meets that writer is queued behind it (its last run kept,
retried after BUSY_RETRY), never recorded as failed. Pure checks: the database and Redis are stubbed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.inventory import asset_records as records
from app.services.inventory import sync as osync

NOW = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    async def set(self, key: str, value: str, *, nx: bool = False, ex: float = 0) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self.values.get(key)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    return fake


def _sync(**kwargs: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "section": "assets",
        "source": "intune",
        "enabled": True,
        "paused_reason": "",
        "last_result": {"added": 1, "updated": 2, "removed": 0, "error": None},
        "last_run_at": datetime(2026, 12, 11, 5, 0, tzinfo=UTC),
        "next_run_at": NOW,
        "frequency": "daily",
        "hour": 6,
        "minute": 0,
        "weekday": 0,
        "timezone": "UTC",
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


class _Db:
    def __init__(self, sync: SimpleNamespace) -> None:
        self.sync = sync
        self.commits = 0

    async def rollback(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def get(self, _model: Any, _id: Any) -> SimpleNamespace:
        return self.sync


@pytest.mark.asyncio
async def test_the_lock_carries_the_run_start(redis: _Redis) -> None:
    sync_id = uuid.uuid4()
    assert await osync.running_since(sync_id) is None
    assert await osync._take_lock(sync_id)
    started = await osync.running_since(sync_id)
    assert started and datetime.fromisoformat(started).tzinfo is not None


@pytest.mark.asyncio
async def test_a_lock_of_an_older_build_reads_running_with_no_start(redis: _Redis) -> None:
    sync_id = uuid.uuid4()
    redis.values[f"copilot:org_context_sync:{sync_id}"] = b"1"
    assert await osync.running_since(sync_id) == ""


def test_queued_when_due_and_not_running() -> None:
    assert osync.is_queued(_sync(), running=False, now=NOW)
    assert not osync.is_queued(_sync(), running=True, now=NOW)
    assert not osync.is_queued(_sync(enabled=False), running=False, now=NOW)
    assert not osync.is_queued(_sync(paused_reason="token revoked"), running=False, now=NOW)
    assert not osync.is_queued(_sync(next_run_at=datetime(2026, 12, 13, 6, 0, tzinfo=UTC)), running=False, now=NOW)


def test_queued_while_waiting_behind_another_writer() -> None:
    later = datetime(2026, 12, 12, 6, 1, tzinfo=UTC)
    waiting = _sync(next_run_at=later, last_result={"added": 0, "queued_behind_writer": True})
    assert osync.is_queued(waiting, running=False, now=NOW)


@pytest.mark.asyncio
async def test_a_run_meeting_another_asset_writer_is_queued_never_failed() -> None:
    sync = _sync()
    db = _Db(sync)
    before = dict(sync.last_result)
    await osync._record_failure(
        db,  # type: ignore[arg-type]
        sync.id,
        records.OrganizationAssetsBusyError(uuid.uuid4()),
        interrupted=False,
        prior=0,
        started=NOW,
        now=NOW,
    )
    assert sync.next_run_at == NOW + osync.BUSY_RETRY
    assert sync.last_result == {**before, "queued_behind_writer": True}
    assert not sync.last_result.get("error")
    assert sync.last_run_at == datetime(2026, 12, 11, 5, 0, tzinfo=UTC)
    assert db.commits == 1
    assert osync.is_queued(sync, running=False, now=NOW)


@pytest.mark.asyncio
async def test_every_sync_of_run_all_meeting_the_writer_ends_queued_none_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nine syncs due at once behind a busy writer: none is recorded as failed, each is queued again."""
    syncs = [_sync() for _ in range(9)]
    by_id = {s.id: s for s in syncs}

    class _Many(_Db):
        async def get(self, _model: Any, wanted: Any) -> SimpleNamespace:
            return by_id[wanted]

        async def execute(self, _stmt: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(by_id)))

    db = _Many(syncs[0])

    async def run_now(_db: Any, _row: Any, *, trigger: str) -> dict[str, Any]:
        raise records.OrganizationAssetsBusyError(uuid.uuid4())

    monkeypatch.setattr(osync, "run_now", run_now)
    assert await osync.run_due_syncs(db, now=NOW) == 0  # type: ignore[arg-type]
    for sync in syncs:
        assert not sync.last_result.get("error")
        assert sync.last_result["queued_behind_writer"] is True
        assert sync.next_run_at == NOW + osync.BUSY_RETRY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_admin", "level", "copilot", "allowed"),
    [
        (True, None, False, True),
        (False, "view", False, True),
        (False, "decide", False, True),
        (False, None, False, False),
        (False, "view", True, False),
    ],
)
async def test_the_syncs_are_read_by_every_ctem_reader_written_by_administrators(
    monkeypatch: pytest.MonkeyPatch, is_admin: bool, level: str | None, copilot: bool, allowed: bool
) -> None:
    from fastapi import HTTPException

    from app.api.v1 import organization_profile as api
    from app.core.config import settings
    from app.services.ctem.core import access as ctem_access

    async def fake_level(_db: Any, _user: Any) -> str | None:
        return level

    monkeypatch.setattr(ctem_access, "level", fake_level)
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: copilot))
    user: Any = SimpleNamespace(is_admin=is_admin)
    if allowed:
        assert await api.require_sync_reader(db=None, user=user) is user  # type: ignore[arg-type]
    else:
        with pytest.raises(HTTPException) as refused:
            await api.require_sync_reader(db=None, user=user)  # type: ignore[arg-type]
        assert refused.value.status_code == 403


@pytest.mark.parametrize(
    ("full_name", "admin", "expected"),
    [
        ("Ada Admin", True, "Ada Admin"),
        ("Ada Admin", False, "Ada Admin"),
        (None, True, "ada@example.com"),
        (None, False, None),
        ("", False, None),
    ],
)
def test_a_reader_never_gets_the_owner_address_as_run_as_name(
    full_name: str | None, admin: bool, expected: str | None
) -> None:
    """#5131 review: run_as_name falls back to the owner's address for administrators only."""
    from app.api.v1 import organization_profile as api

    owner = SimpleNamespace(id=uuid.uuid4(), full_name=full_name, email="ada@example.com")
    assert api._run_as_name(owner, admin=admin) == expected
    assert api._run_as_name(None, admin=admin) is None


def test_every_sync_write_stays_administrators_only() -> None:
    """#5131: the reads open to CTEM readers; Run now, create, edit and delete keep require_admin."""
    from app.api.deps import require_admin
    from app.api.v1 import organization_profile as api

    opened = {"/syncs", "/syncs/{sync_id}/history", "/sources"}
    for route in api.router.routes:
        path = getattr(route, "path", "")
        if not (path.startswith("/syncs") or path.startswith("/sources")):
            continue
        dependant: Any = getattr(route, "dependant", None)
        calls = {dep.call for dep in dependant.dependencies}
        methods: set[str] = set(getattr(route, "methods", None) or ())
        if "GET" in methods and path in opened:
            assert api.require_sync_reader in calls, path
        elif methods & {"POST", "PUT", "PATCH", "DELETE"}:
            assert require_admin in calls, (path, methods)
