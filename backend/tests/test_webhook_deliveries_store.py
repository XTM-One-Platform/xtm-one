# SPDX-License-Identifier: Apache-2.0

"""The store of the inbound webhook calls on a real PostgreSQL: its ceiling, its counts, its retention, and that a call never waits for it."""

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
from sqlalchemy import func, select, update
from starlette.requests import Request

from app.api.webhook_recording import RecordedEventRoute, RecordedRoute
from app.core.config import settings
from app.core.database import async_session
from app.models.audit_log import AuditLog
from app.models.platform_settings import PlatformSettings
from app.models.webhook_call import WebhookCall, WebhookCallCount
from app.services import audit_retention
from app.services import webhook_call_store as kept
from app.services import webhook_deliveries as calls
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A store of this test's own, and the sender address of its calls."""
    monkeypatch.setattr(calls, "_lost", 0)
    monkeypatch.setattr(calls, "_failing", False)
    calls._pending.clear()
    tables = [model.__table__ for model in (WebhookCall, WebhookCallCount, PlatformSettings, AuditLog)]
    async with scratch_database("webhook_store", tables=tables):  # type: ignore[arg-type]
        yield "203.0.113.7"
        await calls.flush()


async def _stored(model: Any = WebhookCall, *conditions: Any) -> int:
    async with async_session() as db:
        return int(await db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0)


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
async def test_a_burst_stays_within_the_ceiling_and_the_number_left_out_is_told(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "webhook_calls_max_rows_per_hour", 100)
    at = datetime.now(UTC)
    earlier = _call(store, at=at - timedelta(hours=2))
    await _record(earlier, *(_call(store, at=at) for _ in range(1_300)))
    # The refused calls take the room of no other kind, nor of another hour.
    await _record(_call(store, calls.VERIFIED, calls.STARTED, at=at))
    assert await _stored(WebhookCall, WebhookCall.verdict == calls.REFUSED) == 101

    read = await kept.read_calls(kept.CallFilter(), limit=200)
    assert (read.total, read.left_out, read.not_recorded) == (102, 1_200, 0)
    assert (read.verdicts["refused"], read.verdicts["verified"]) == (1_301, 1)
    assert [(s["address"], s["total"]) for s in read.senders] == [(store, 1_302)]


@pytest.mark.asyncio
async def test_verified_calls_that_start_nothing_are_counted_not_stored(store: str) -> None:
    await _record(*(_call(store, calls.VERIFIED, calls.NO_MATCH) for _ in range(700)))
    assert await _stored() == 0
    read = await kept.read_calls(kept.CallFilter())
    assert (sum(row["count"] for row in read.rows), read.left_out) == (700, 0)
    assert all(row["id"] is None and row["window_seconds"] == 3600 for row in read.rows)


@pytest.mark.asyncio
async def test_the_counters_of_an_hour_are_bounded_and_say_what_they_could_not_place(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kept, "MAX_COUNTERS_PER_HOUR", 10)
    at = datetime.now(UTC)
    # Two batches: the second reads what the first counted.
    await _record(*(_call(f"198.51.100.{n}", at=at) for n in range(1, 8)))
    await _record(*(_call(f"198.51.100.{n}", at=at) for n in range(8, 41)))
    assert await _stored(WebhookCallCount) == 11
    since = at - timedelta(hours=1)
    read = await kept.read_calls(kept.CallFilter(since=since))
    assert read.verdicts["refused"] == 40
    assert next(s for s in read.senders if s["others"])["total"] == 30
    one = await kept.read_calls(kept.CallFilter(since=since, addresses=("198.51.100.1",)))
    assert (one.verdicts["refused"], one.not_attributed) == (1, 30)
    # Not placed by the counts, and still found by its own row.
    late = await kept.read_calls(kept.CallFilter(since=since, addresses=("198.51.100.40",)))
    assert (late.total, late.verdicts["refused"]) == (1, 0)


@pytest.mark.asyncio
async def test_a_page_is_cut_in_one_order_over_calls_and_counted_hours(store: str) -> None:
    now = datetime.now(UTC)
    recorded = [_call(store, at=now - timedelta(minutes=20 * n)) for n in range(6)]
    counted = [_call(store, calls.VERIFIED, calls.NO_MATCH, at=now - timedelta(hours=n)) for n in range(3)]
    await _record(*recorded, *counted)
    wanted = kept.CallFilter(since=now - timedelta(hours=5))
    whole = await kept.read_calls(wanted, limit=50)
    assert whole.total == len(whole.rows) == 9
    assert [row["at"] for row in whole.rows] == sorted((row["at"] for row in whole.rows), reverse=True)
    for sort in kept.SORT_COLUMNS:
        for descending in (True, False):
            pages = [
                row
                for offset in range(0, 9, 4)
                for row in (
                    await kept.read_calls(wanted, limit=4, offset=offset, sort=sort, descending=descending)
                ).rows
            ]
            assert sorted(map(repr, pages)) == sorted(map(repr, whole.rows)), (sort, descending)


@pytest.mark.asyncio
async def test_calls_counted_together_name_neither_a_sender_nor_a_target(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kept, "MAX_COUNTERS_PER_HOUR", 10)
    at = datetime.now(UTC)
    await _record(*(_call(f"198.51.100.{n}", calls.VERIFIED, calls.NO_MATCH, at=at) for n in range(1, 41)))
    read = await kept.read_calls(kept.CallFilter(since=at - timedelta(hours=1)), limit=200)
    together = [row for row in read.rows if row["others"]]
    assert [(row["address"], row["target"], row["count"]) for row in together] == [(None, "", 30)]
    assert {row["address"] for row in read.rows if not row["others"]} == {f"198.51.100.{n}" for n in range(1, 11)}
    assert kept.OTHER_ADDRESSES not in {row["address"] for row in read.rows}


async def _keep_for(days: int) -> None:
    from app.api.v1.platform_settings_helpers import get_platform_settings

    async with async_session() as db:
        await get_platform_settings(db)
        await db.execute(update(PlatformSettings).values(audit_log_retention_days=days))
        await db.commit()


async def _purge(days: int, now: datetime) -> int:
    async with async_session() as db:
        return await audit_retention.purge_expired_webhook_calls(db, days, now=now)


@pytest.mark.asyncio
async def test_the_calls_leave_at_the_audit_log_retention_and_not_before(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC).replace(minute=30, second=0, microsecond=0)
    cut = now - timedelta(days=90)
    ages = {
        "just past": cut - timedelta(seconds=1),
        "just inside": cut + timedelta(seconds=1),
        "the hour before": cut - timedelta(hours=1),
        "recent": now - timedelta(days=1),
    }
    rows = {name: _call(store, at=at) for name, at in ages.items()}
    await _record(*rows.values())
    # Batches of one: the purge goes on until nothing is left to delete.
    monkeypatch.setattr(audit_retention, "_BATCH_SIZE", 1)
    # Two rows, and the count of the hour that is past the window whole.
    assert await _purge(90, now) == 3
    async with async_session() as db:
        left = {str(value) for value in await db.scalars(select(WebhookCall.id))}
    assert left == {rows["just inside"].id, rows["recent"].id}
    assert await _stored(WebhookCallCount) == 2
    assert await _purge(90, now) == 0


@pytest.mark.asyncio
async def test_a_lower_audit_log_retention_applies_to_the_calls(store: str) -> None:
    now = datetime.now(UTC)
    await _record(_call(store, at=now - timedelta(days=40)), _call(store, at=now - timedelta(days=5)))
    wanted = kept.CallFilter(since=now - timedelta(days=400))
    read = await kept.read_calls(wanted)
    assert (read.retention_days, read.total) == (90, 2)
    await _keep_for(30)
    # Not shown any more before the purge has run, and gone once it has.
    read = await kept.read_calls(wanted)
    assert (read.retention_days, read.total, read.verdicts["refused"]) == (30, 1, 1)
    assert await _purge(30, now) == 2
    assert await _stored() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["purge_expired_audit_logs", "purge_expired_webhook_calls"])
async def test_a_purge_that_fails_does_not_stop_the_other(
    store: str, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    from app.services import autonomous, trace_storage

    ran: list[str] = []

    def _purge_named(name: str) -> Any:
        async def _run(*_args: object, **_kwargs: object) -> int:
            ran.append(name)
            if name == broken:
                raise RuntimeError("down")
            return 0

        return _run

    for name in ("purge_expired_audit_logs", "purge_expired_webhook_calls"):
        monkeypatch.setattr(audit_retention, name, _purge_named(name))
    monkeypatch.setattr(trace_storage, "purge_expired_traces", _purge_named("traces"))
    monkeypatch.setattr(trace_storage, "aggregate_daily_stats", _purge_named("stats"))
    monkeypatch.setattr(autonomous, "_trace_purge_tick_counter", autonomous._TRACE_PURGE_INTERVAL - 1)
    async with async_session() as db:
        await autonomous._run_trace_storage_maintenance(db)
    assert {"purge_expired_audit_logs", "purge_expired_webhook_calls"} <= set(ran)


@pytest.mark.asyncio
async def test_a_run_started_after_the_answer_joins_its_call(store: str) -> None:
    call = _call(store, calls.VERIFIED, calls.HANDLED)
    await _record(call)
    run_id = "11111111-1111-1111-1111-111111111111"
    for _twice in range(2):
        calls.link_run({"type": "webhook", calls.CALL_ID_CONTEXT: call.id}, run_id)
        await calls.flush()
    read = await kept.read_calls(kept.CallFilter(run_id=run_id))
    assert [(row["id"], row["outcome"], row["runs"]) for row in read.rows] == [(call.id, calls.STARTED, [run_id])]
    # The counts say the same.
    read = await kept.read_calls(kept.CallFilter())
    assert (read.outcomes, read.left_out) == ({calls.STARTED: 1}, 0)


@pytest.mark.asyncio
async def test_a_run_told_before_its_call_is_stored_is_tried_again(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run started on another process, which wrote before the one that answered the call."""
    monkeypatch.setattr(calls, "_RETRY_SECONDS", 0.05)
    call = _call(store, calls.VERIFIED, calls.HANDLED)
    run_id = str(uuid.uuid4())
    calls.link_run({"type": "webhook", calls.CALL_ID_CONTEXT: call.id}, run_id)
    await calls.flush()
    await _record(call)
    await asyncio.sleep(0.2)
    assert [row["id"] for row in (await kept.read_calls(kept.CallFilter(run_id=run_id))).rows] == [call.id]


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
    read = await kept.read_calls(kept.CallFilter())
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
        read = await kept.read_calls(kept.CallFilter())
        assert read.rows[0]["address"] == address


@pytest.mark.asyncio
async def test_a_failure_after_the_check_reads_failed_without_its_words(store: str) -> None:
    async def endpoint(provider: str, request: Request) -> dict[str, str]:
        calls.note_proof(calls.SIGNATURE)
        raise HTTPException(status_code=400, detail="what the sender wrote")

    await _send(_application(RecordedEventRoute, endpoint), store)
    (row,) = (await kept.read_calls(kept.CallFilter())).rows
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
    (row,) = (await kept.read_calls(kept.CallFilter())).rows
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

    async def _hang(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(calls, "_WRITE_TIMEOUT_SECONDS", 0.2)
    with monkeypatch.context() as broken:
        broken.setattr(kept, "write", _hang)
        started = time.monotonic()
        assert await _send(_application(RecordedEventRoute, endpoint), store) == 200
        assert time.monotonic() - started < 0.2
        await calls.flush()
    # Lost, and said.
    monkeypatch.setattr(calls, "_WRITE_TIMEOUT_SECONDS", 5.0)
    assert (await kept.read_calls(kept.CallFilter())).not_recorded == 1


@pytest.mark.asyncio
async def test_an_outage_is_logged_once_until_a_write_succeeds(
    store: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _down(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("down")

    for _outage in range(2):
        with monkeypatch.context() as broken:
            broken.setattr(kept, "write", _down)
            for _ in range(3):
                await _record(_call(store))
        await _record(_call(store))
    assert [r.name for r in caplog.records if "not recorded" in r.getMessage()] == [calls.logger.name] * 2
    assert (await kept.read_calls(kept.CallFilter())).not_recorded == 6


@pytest.mark.asyncio
async def test_a_full_queue_drops_and_counts(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calls, "MAX_PENDING", 3)
    for _ in range(5):
        calls._enqueue(_call(store))
    await calls.flush()
    read = await kept.read_calls(kept.CallFilter())
    assert (read.total, read.not_recorded) == (3, 2)


@pytest.mark.asyncio
async def test_a_call_waits_for_no_session_and_a_burst_shares_one(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    opened: list[bool] = []

    def _session() -> Any:
        opened.append(calls._current.get() is None)
        return async_session()

    async def endpoint(provider: str, request: Request) -> dict[str, str]:
        calls.note_proof(calls.TOKEN)
        return {"status": "ok"}

    application = _application(RecordedEventRoute, endpoint)
    # Long enough for a slow machine to send them all first.
    monkeypatch.setattr(calls, "_GATHER_SECONDS", 30.0)
    monkeypatch.setattr(database, "async_session", _session)
    for _ in range(50):
        assert await _send(application, store) == 200
    assert opened == []
    await calls.flush()
    assert opened == [True]
    assert (await kept.read_calls(kept.CallFilter())).verdicts["verified"] == 50


@pytest.mark.asyncio
async def test_writers_of_several_processes_share_the_ceiling(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "webhook_calls_max_rows_per_hour", 100)
    at = datetime.now(UTC)
    batches = [[_call(store, at=at) for _ in range(60)] for _ in range(4)]
    await asyncio.gather(*(kept.write(batch, 0, timeout=5.0) for batch in batches))
    read = await kept.read_calls(kept.CallFilter())
    assert (read.total, read.left_out, read.verdicts["refused"]) == (100, 140, 240)
