# SPDX-License-Identifier: Apache-2.0

"""The store of the inbound webhook calls: its caps, its counts, and that a call never waits for it."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from fastapi import APIRouter, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from app.api.webhook_recording import RecordedEventRoute, RecordedRoute
from app.core.config import settings
from app.core.redis import redis_client
from app.services import webhook_deliveries as calls

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A store of this test's own, and the sender address of its calls."""
    pool: Any = (await redis_client()).connection_pool
    pool.reset()
    monkeypatch.setattr(calls, "KEY_PREFIX", f"webhook_calls_test_{uuid.uuid4().hex}:")
    monkeypatch.setattr(calls, "_lost", 0)
    monkeypatch.setattr(calls, "_failing", False)
    calls._pending.clear()
    yield "203.0.113.7"
    await calls.flush()
    redis = await redis_client()
    async for key in redis.scan_iter(match=f"{calls.KEY_PREFIX}*"):
        await redis.delete(key)
    await redis.connection_pool.disconnect(inuse_connections=True)


def _call(
    address: str, verdict: str = calls.REFUSED, outcome: str = calls.NOT_PROCESSED, **facts: Any
) -> calls.Delivery:
    values: dict[str, Any] = {
        "at": datetime.now(UTC),
        "route": "provider",
        "target": "provider:github",
        "provider": "github",
    } | facts
    return calls.Delivery(
        id=str(uuid.uuid4()), address=address, verdict=verdict, outcome=outcome, recorded=True, **values
    )


async def _record(*deliveries: calls.Delivery) -> None:
    for delivery in deliveries:
        calls._enqueue(delivery)
        if len(calls._pending) >= calls.MAX_PENDING - 1:
            await calls.flush()
    await calls.flush()


@pytest.mark.asyncio
async def test_a_burst_stays_within_the_cap_and_the_number_left_out_is_told(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "webhook_calls_max_records", 100)
    started = _call(store, calls.VERIFIED, calls.STARTED, runs=["r"])
    await _record(started, *(_call(store) for _ in range(1_300)))
    redis = await redis_client()
    assert await redis.xlen(calls._record_key("refused")) == 100
    # The refused calls evicted none of another kind.
    assert await redis.xlen(calls._record_key("runs")) == 1

    read = await calls.read_calls(calls.CallFilter(), limit=200)
    assert (read.total, read.left_out, read.not_recorded) == (101, 1_200, 0)
    assert (read.verdicts["refused"], read.verdicts["verified"]) == (1_300, 1)
    assert [(s["address"], s["total"]) for s in read.senders] == [(store, 1_301)]


@pytest.mark.asyncio
async def test_verified_calls_that_start_nothing_are_counted_not_stored(store: str) -> None:
    await _record(*(_call(store, calls.VERIFIED, calls.NO_MATCH) for _ in range(700)))
    redis = await redis_client()
    assert [key async for key in redis.scan_iter(match=f"{calls.KEY_PREFIX}records:*")] == []
    read = await calls.read_calls(calls.CallFilter())
    assert sum(row["count"] for row in read.rows) == 700
    assert all(row["id"] is None and row["window_seconds"] == 3600 for row in read.rows)


@pytest.mark.asyncio
async def test_the_counters_of_an_hour_are_bounded_and_say_what_they_could_not_place(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calls, "MAX_COUNTERS_PER_HOUR", 10)
    at = datetime.now(UTC)
    await _record(*(_call(f"198.51.100.{n}", at=at) for n in range(1, 41)))
    redis = await redis_client()
    assert await redis.hlen(calls._counts_key(calls.REFUSED, calls._hour(at))) <= 11  # type: ignore[misc]
    read = await calls.read_calls(calls.CallFilter(since=at - timedelta(hours=1)))
    assert read.verdicts["refused"] == 40
    assert next(s for s in read.senders if s["others"])["total"] == 30
    one = await calls.read_calls(calls.CallFilter(since=at - timedelta(hours=1), addresses=("198.51.100.1",)))
    assert (one.verdicts["refused"], one.not_attributed) == (1, 30)


@pytest.mark.asyncio
async def test_calls_counted_together_name_neither_a_sender_nor_a_target(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calls, "MAX_COUNTERS_PER_HOUR", 10)
    at = datetime.now(UTC)
    await _record(*(_call(f"198.51.100.{n}", calls.VERIFIED, calls.NO_MATCH, at=at) for n in range(1, 41)))
    read = await calls.read_calls(calls.CallFilter(since=at - timedelta(hours=1)), limit=200)
    together = [row for row in read.rows if row["others"]]
    assert [(row["address"], row["target"], row["count"]) for row in together] == [(None, "", 30)]
    assert {row["address"] for row in read.rows if not row["others"]} == {f"198.51.100.{n}" for n in range(1, 11)}
    assert calls.OTHER_ADDRESSES not in {row["address"] for row in read.rows}


@pytest.mark.asyncio
async def test_records_past_the_retention_leave(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    await _record(_call(store))
    redis = await redis_client()
    assert 0 < await redis.ttl(calls._record_key("refused")) <= calls.retention_days() * 86_400
    old = int((datetime.now(UTC) - timedelta(days=calls.retention_days(), hours=1)).timestamp() * 1000)
    await redis.xadd(calls._record_key("unverified"), {"v": "{}"}, id=f"{old}-0")
    await calls.purge()
    assert await redis.xlen(calls._record_key("unverified")) == 0
    assert await redis.xlen(calls._record_key("refused")) == 1
    monkeypatch.setattr(settings, "webhook_calls_retention_days", 4_000)
    assert calls.retention_days() == 30


@pytest.mark.asyncio
async def test_a_run_started_after_the_answer_joins_its_call(store: str) -> None:
    call = _call(store, calls.VERIFIED, calls.HANDLED)
    await _record(call)
    calls.link_run({"type": "webhook", calls.CALL_ID_CONTEXT: call.id}, "11111111-1111-1111-1111-111111111111")
    read = await calls.read_calls(calls.CallFilter(run_id="11111111-1111-1111-1111-111111111111"))
    assert [(row["id"], row["outcome"]) for row in read.rows] == [(call.id, calls.STARTED)]


def _application(route_class: type, endpoint: Any) -> FastAPI:
    router = APIRouter(route_class=route_class)
    router.post("/providers/{provider}")(endpoint)
    application = FastAPI()
    application.include_router(router)
    return application


async def _send(application: FastAPI, address: str, **headers: str) -> int:
    transport = ASGITransport(app=application, client=(address, 1), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return (await client.post("/providers/github", content=b"{}", headers=headers)).status_code


@pytest.mark.asyncio
async def test_an_accepted_call_no_check_vouched_for_reads_unverified(store: str) -> None:
    async def endpoint(provider: str, request: Request) -> dict[str, str]:
        return {"status": "ok"}

    for route_class in (RecordedEventRoute, RecordedRoute):
        assert await _send(_application(route_class, endpoint), store) == 200
    read = await calls.read_calls(calls.CallFilter())
    assert sorted((row["verdict"], row["outcome"]) for row in read.rows) == [
        ("unverified", "handled"),
        ("unverified", "no_match"),
    ]


@pytest.mark.asyncio
async def test_the_sender_address_follows_the_trusted_proxy_setting(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def endpoint(provider: str, request: Request) -> dict[str, str]:
        return {"status": "ok"}

    application = _application(RecordedEventRoute, endpoint)
    for trusted, address in ((False, store), (True, "192.0.2.99")):
        monkeypatch.setattr(settings, "trust_proxy_headers", trusted)
        await _send(application, store, **{"X-Forwarded-For": "192.0.2.99"})
        read = await calls.read_calls(calls.CallFilter())
        assert read.rows[0]["address"] == address


@pytest.mark.asyncio
async def test_a_failure_after_the_check_reads_failed_without_its_words(store: str) -> None:
    async def endpoint(provider: str, request: Request) -> dict[str, str]:
        calls.note_proof(calls.SIGNATURE)
        raise HTTPException(status_code=400, detail="what the sender wrote")

    await _send(_application(RecordedEventRoute, endpoint), store)
    (row,) = (await calls.read_calls(calls.CallFilter())).rows
    assert (row["verdict"], row["outcome"], row["reason_code"], row["reason"]) == (
        "verified",
        "failed",
        "malformed",
        "",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proven", "error", "verdict", "outcome", "code"),
    [
        (False, HTTPException(401, "missing signature"), "refused", "not_processed", "not_authenticated"),
        (False, HTTPException(413, "what the sender wrote"), "refused", "not_processed", "too_large"),
        (False, HTTPException(429, "what the sender wrote"), "refused", "not_processed", "too_many_calls"),
        (True, HTTPException(403, {"code": "license_required"}), "verified", "not_started", "runs_off"),
        (True, HTTPException(429, "queue full"), "verified", "not_started", "runs_busy"),
        (True, HTTPException(503, "what the sender wrote"), "verified", "failed", "unavailable"),
        (True, ValueError("what the sender wrote"), "verified", "failed", "platform_error"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else str(value),
)
async def test_the_reason_is_a_code_the_page_translates(
    store: str, proven: bool, error: Exception, verdict: str, outcome: str, code: str
) -> None:
    async def endpoint(provider: str, request: Request) -> dict[str, str]:
        if proven:
            calls.note_proof(calls.SIGNATURE)
        raise error

    await _send(_application(RecordedRoute, endpoint), store)
    (row,) = (await calls.read_calls(calls.CallFilter())).rows
    assert (row["verdict"], row["outcome"], row["reason_code"]) == (verdict, outcome, code)
    # Words come with a sender check alone: the others may quote what was sent, or name the platform's code.
    assert row["reason"] == ("Missing signature" if code == "not_authenticated" else "")


@pytest.mark.asyncio
async def test_a_store_that_does_not_answer_neither_slows_nor_fails_a_call(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def endpoint(provider: str, request: Request) -> dict[str, str]:
        calls.note_proof(calls.TOKEN)
        return {"status": "ok"}

    async def _hang(*_args: object) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(calls, "_REDIS_TIMEOUT_SECONDS", 0.2)
    with monkeypatch.context() as broken:
        broken.setattr(calls, "_write", _hang)
        started = time.monotonic()
        assert await _send(_application(RecordedEventRoute, endpoint), store) == 200
        assert time.monotonic() - started < 0.2
        await calls.flush()
    # Lost, and said.
    monkeypatch.setattr(calls, "_REDIS_TIMEOUT_SECONDS", 2.0)
    assert (await calls.read_calls(calls.CallFilter())).not_recorded == 1


@pytest.mark.asyncio
async def test_an_outage_is_logged_once_until_a_write_succeeds(
    store: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _down(*_args: object) -> None:
        raise ConnectionError("down")

    for _outage in range(2):
        with monkeypatch.context() as broken:
            broken.setattr(calls, "_write", _down)
            for _ in range(3):
                await _record(_call(store))
        await _record(_call(store))
    assert [r.name for r in caplog.records if "not recorded" in r.getMessage()] == [calls.logger.name] * 2
    assert (await calls.read_calls(calls.CallFilter())).not_recorded == 6


@pytest.mark.asyncio
async def test_a_full_queue_drops_and_counts(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calls, "MAX_PENDING", 3)
    for _ in range(5):
        calls._enqueue(_call(store))
    await calls.flush()
    read = await calls.read_calls(calls.CallFilter())
    assert (read.total, read.not_recorded) == (3, 2)


@pytest.mark.asyncio
async def test_recording_opens_no_database_session(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a database session was opened")

    async def endpoint(provider: str, request: Request) -> dict[str, str]:
        calls.note_proof(calls.TOKEN)
        return {"status": "ok"}

    application = _application(RecordedEventRoute, endpoint)
    monkeypatch.setattr(database, "async_session", _refuse)
    for _ in range(50):
        assert await _send(application, store) == 200
    assert (await calls.read_calls(calls.CallFilter())).verdicts["verified"] == 50
