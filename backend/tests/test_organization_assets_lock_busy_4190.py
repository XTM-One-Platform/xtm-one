"""The organization asset lock answers busy instead of a cancelled statement (#4190)."""

from __future__ import annotations

import uuid

import pytest

from app.services import organization_asset_records as records


class _Result:
    def __init__(self, value: bool):
        self.value = value

    def scalar(self) -> bool:
        return self.value


class _LockSession:
    """A session double whose ``pg_try_advisory_xact_lock`` answers from a script."""

    def __init__(self, answers: list[bool]):
        self.answers, self.statements = list(answers), []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        value = self.answers.pop(0) if self.answers else False

        return _Result(value)


@pytest.mark.asyncio
async def test_the_lock_is_tried_never_waited_for_under_the_statement_timeout(monkeypatch):
    monkeypatch.setattr(records, "LOCK_POLL_SECONDS", 0)
    session = _LockSession([False, False, True])
    await records._lock(session, uuid.uuid4())
    assert len(session.statements) == 3
    assert all("pg_try_advisory_xact_lock" in s for s in session.statements)
    assert not any("pg_advisory_xact_lock(" in s for s in session.statements)


@pytest.mark.asyncio
async def test_a_lock_held_past_the_bound_answers_busy(monkeypatch):
    monkeypatch.setattr(records, "LOCK_POLL_SECONDS", 0)
    monkeypatch.setattr(records, "LOCK_WAIT_SECONDS", 0)
    org = uuid.uuid4()
    with pytest.raises(records.OrganizationAssetsBusyError) as raised:
        await records._lock(_LockSession([False]), org)
    assert raised.value.organization_id == org
    assert str(raised.value) == records.BUSY_MESSAGE


def test_busy_is_a_transient_error_the_scheduler_retries():
    from app.services import organization_context_sync as osync

    assert osync.is_transient(records.OrganizationAssetsBusyError(uuid.uuid4()))
    assert osync.records_busy_error() is records.OrganizationAssetsBusyError


@pytest.mark.asyncio
async def test_lock_seconds_left_reads_the_run_lock_ttl(monkeypatch):
    from app.core import redis as redis_module
    from app.services import organization_context_sync as osync

    ttls = {"ttl": 300}

    class _Redis:
        async def ttl(self, _key):
            return ttls["ttl"]

    async def _client():
        return _Redis()

    monkeypatch.setattr(redis_module, "redis_client", _client)
    assert await osync.lock_seconds_left(uuid.uuid4()) == 300
    ttls["ttl"] = -2  # no key: no run in progress
    assert await osync.lock_seconds_left(uuid.uuid4()) is None


def test_queue_now_sets_next_run_at_for_the_scheduler():
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from app.services import organization_context_sync as osync

    sync = SimpleNamespace(next_run_at=None)
    when = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    assert osync.queue_now(sync, when) == when and sync.next_run_at == when
